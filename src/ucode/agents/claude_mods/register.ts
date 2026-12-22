import type { EngineInterface, On, PluginOptions, PromptOrigin } from 'claude-code';
import { accumulateUsage, CACHE_SPLIT_KEYS, normalizeUsage, num, REQUEST_HISTORY_LIMIT, TOKEN_KEYS, validTokenUsage, validUsageEntry, type Totals } from './usage.ts';
import { GRACE_MS, PLUGIN_NAME, SUPERVISION_STOPPED_MESSAGE, WaitState, registerBackgroundWait } from './background-wait.ts';
import {
  endStatusBandTurn,
  holdStatusBand,
  markModelListUnsupported,
  registerStatusBand,
  settleStartupValidation,
  showStatusBand,
  skipStartupValidation,
  startStartupValidation,
  startStatusBandTurn,
  warnUnsupportedModelList,
  warnValidationFailed,
} from './smart-routing-status.ts';
import { endSubagentRoutingTurn, promoteBriefRetry, readSessionUserTask, registerSubagentRouting, routeAgentStream, routedDisplays, routedModels, savedRoutedDisplay, servingRootModel } from './subagent-routing.ts';
import {
  CLI_AGENT,
  MODEL_SET_PREFIX,
  MODEL_KEPT_PREFIX,
  CLI_MODULE,
  SESSION_ENV_MODULE,
  DISABLE_ROUTING_FLAG,
  ENABLE_ROUTING_FLAG,
  envBool,
  ROUTING_CONTROL_KEYS,
  SMART_ROUTER_OFF_REPLY,
  SMART_ROUTER_ON_REPLY,
  OMNI_LAUNCH_MODE,
  UNSUPPORTED_MODEL_LIST_WARNING,
  VALIDATION_FAILED_WARNING,
  VALIDATION_TIMED_OUT_REASON,
} from './constants.ts';
import { createIsaacFeedbackState, offFeedbackRequired, parseSmartRouterCommand, registerIsaacFeedback, RoutingControlError, type RoutingControlResult } from './isaac-feedback.ts';
import { canReviewRewrittenSpawn, hasReviewGate, isRoutingEnabled } from './routing-state.ts';
import { registerSmartRouterDebug } from './smart-router-debug.ts';
import {
  LOGS_COMMAND_TIMEOUT_MS,
  ROUTING_LOGS_PANE,
  age,
  applyRoutingLogsRead,
  logsReaderCommand,
  registerRoutingLogs,
  routingLogsPaneClosed,
  routingLogsPaneOpen,
} from './routing-logs.ts';

// Shared helpers stay here: 2.1.290 cannot validate EngineInterface parameters
// across imports. Engine calls inside inline event handlers are supported.
const MAX_INSPECTION_STEPS = 2;
const NATIVE_DEFAULT_CEILING_MS = 600_000;

type BackgroundStepStream = ReturnType<EngineInterface['turn']['step']>;

async function* trackBackgroundStep(
  $: EngineInterface, state: WaitState, request: { agentId?: string; turnId: string; index: number }, stream: BackgroundStepStream,
): BackgroundStepStream {
  if (!state.active && !state.inspection) return yield* stream;
  const id = request.agentId;
  state.progress(id);
  try {
    if (!id && state.inspection && request.turnId === state.inspection.turnId
        && (!state.active || state.stoppingInspection || ++state.inspection.steps > MAX_INSPECTION_STEPS)) {
      try { await stopInspection($, state); }
      catch { state.stopObserving(); }
      // An absent result makes native skip this hook and forward the request.
      // Finish the cancelled step explicitly without consuming its model stream.
      return { turnId: request.turnId, index: request.index, answer: '', toolUses: [] };
    }
    let send: unknown;
    while (true) {
      const result = await stream.next(send);
      if (result.done) return result.value;
      if (['text', 'thinking', 'tool', 'input'].includes(result.value.kind)) state.progress(id);
      send = yield result.value;
    }
  } catch (error) {
    // A cancellation thrown into the step must reach the inner pipeline, not
    // silently complete it; the finally still ends the stream afterwards.
    await stream.throw(error).catch(() => {});
    throw error;
  } finally { await stream.return({ turnId: request.turnId, index: request.index, answer: '', toolUses: [] }); }
}

async function startBackgroundWait($: EngineInterface, state: WaitState, interactive: boolean): Promise<void> {
  await endBackgroundWait($, state);
  if (interactive) return;
  const epoch = state.epoch;
  const raw = await $.env.get('UG_CLAUDE_BACKGROUND_IDLE_TIMEOUT_MS');
  if (!raw || !/^\d+$/.test(raw)) return;
  const timeout = Number(raw);
  if (!Number.isSafeInteger(timeout) || timeout < 1000) return;
  // An explicit native setting (including zero) is the caller's policy.
  if (await $.env.get('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS') !== undefined) return;
  const [core, prerelease] = (await $.session.version()).version.split('+', 1)[0].split('-', 2);
  const [major = 0, minor = 0, patch = 0] = core.split('.').map(part => parseInt(part, 10));
  if (!(major > 2 || major === 2 && (minor > 1 || minor === 1 && (patch > 325 || patch === 325 && prerelease === undefined)))) return;
  if (epoch !== state.epoch) return;
  state.idleMs = timeout;
  state.active = true;
  state.timer = $.clock.every(1000, async () => {
    if (state.ticking || epoch !== state.epoch) return;
    state.ticking = true;
    try { await (state.tickDone = tick($, state, epoch)); }
    catch {
      // The last written value is finite even if the plugin or its APIs fail.
      state.stopObserving();
      $.ui.log(SUPERVISION_STOPPED_MESSAGE);
    } finally { state.ticking = false; state.tickDone = undefined; }
  });
}

async function tick($: EngineInterface, state: WaitState, epoch: number): Promise<void> {
  const now = await $.clock.now();
  const agents = await $.agent.list();
  if (epoch !== state.epoch) return;
  if (await $.env.get('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS') !== state.writtenCeiling) {
    state.stopObserving(); // A later caller/plugin setting takes precedence too.
    return;
  }
  if (epoch !== state.epoch) return;
  const running = new Set(agents.filter(a => a.status === 'running' || a.status === 'waiting').map(a => a.id));
  for (const id of state.children.keys()) if (!running.has(id)) state.children.delete(id);
  for (const id of running) {
    const child = state.child(id, now);
    if (state.activity.has(id)) child.progress = now;
  }
  state.activity.clear();
  if (state.idleSince === undefined) return;
  // A waiting parent is healthy while its own child is still working. Other
  // branches and running ancestors retain their independent inactivity deadlines.
  const delegated = new Set(agents.filter(a => running.has(a.id)).map(a => a.parentId));
  const waiting = new Set(agents.filter(a => a.status === 'waiting').map(a => a.id));
  // A waiting parent covered by a running descendant stays healthy while that
  // descendant works; renew it so it is not instantly due when it finishes.
  for (const [id, child] of state.children) {
    if (waiting.has(id) && delegated.has(id)) child.progress = now;
  }
  const deadlines = [...state.children].filter(([id]) => !waiting.has(id) || !delegated.has(id)).map(([id, child]) => ({
    id, at: Math.max(child.progress + state.idleMs, ...child.tools.values()),
  }));
  if (!deadlines.length) {
    if (state.writtenCeiling !== undefined) await $.env.set('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS', undefined);
    state.writtenCeiling = undefined;
    return;
  }
  const due = deadlines.filter(d => d.at <= now);
  if (due.length && !state.inspected) state.inspectionAt = now;
  // The native ceiling stops all children. Keep it beyond every justified
  // deadline so an inactive branch cannot kill a healthy sibling.
  const stopAt = Math.max(...deadlines.map(d => d.at), state.inspectionAt ?? 0) + GRACE_MS;
  const ceiling = String(Math.max(NATIVE_DEFAULT_CEILING_MS, Math.ceil(stopAt - state.idleSince)));
  if (ceiling !== state.writtenCeiling) {
    await $.env.set('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS', ceiling);
    state.writtenCeiling = ceiling;
  }
  if (epoch !== state.epoch || state.idleSince === undefined || !due.length || state.inspected) return;
  // At most one automatic inspection per invocation. Native completion
  // notifications still deliver results normally, without polling the model.
  state.inspected = true;
  state.inspectionText = `Background work has made no observed progress within its inactivity window: ${due.map(d => d.id).join(', ')}. `
    + 'Inspect these existing agents once and report any incomplete work. If a result has arrived, use it. '
    + 'Do not restart work, spawn a monitor, or poll repeatedly. Preserve permissions, stops and the caller\'s budget. '
    + `This inspection has at most ${MAX_INSPECTION_STEPS} parent model steps and ${GRACE_MS / 1000} seconds; the native finite wait limit remains active.`;
  const inspectionText = state.inspectionText;
  try { await $.env.set('UCODE_CLAUDE_INSPECTION_TEXT', inspectionText); }
  catch { $.ui.log('Could not identify the background inspection to Smart Router.'); return; }
  if (epoch !== state.epoch) {
    await $.env.set('UCODE_CLAUDE_INSPECTION_TEXT', undefined).catch(() => {
      $.ui.log('Could not clear the background inspection marker.');
    });
    return;
  }
  void $.prompt.submit({ text: inspectionText }).finally(() =>
    $.env.set('UCODE_CLAUDE_INSPECTION_TEXT', undefined).catch(() => {
      $.ui.log('Could not clear the background inspection marker.');
    }),
  ).catch(() => {});
}

async function completeBackgroundWait($: EngineInterface, state: WaitState, agentId: string | undefined, aborted: boolean): Promise<void> {
  if (agentId) { state.progress(agentId); return; }
  const stoppedInspection = state.stoppingInspection;
  state.stoppingInspection = false;
  state.inspection = undefined;
  // The inspection's own wall-clock deadline ends with its turn.
  state.inspectionTimer?.cancel();
  state.inspectionTimer = undefined;
  if (!state.active) return;
  if (aborted && !stoppedInspection) { state.reset(); return; }
  const epoch = state.epoch;
  const now = await $.clock.now();
  if (epoch === state.epoch) state.idleSince = now;
}

async function stopInspection($: EngineInterface, state: WaitState): Promise<void> {
  if (!state.inspection || state.stoppingInspection) return;
  // Our inspection budget must not end protection for healthy children. A
  // cancellation from the caller still stops supervision in turn.complete.
  // Claim the abort before awaiting it, and retain ownership until turn.complete:
  // the step and clock limits may overlap while native completion is pending.
  state.stoppingInspection = true;
  // A failed abort still consumes this attempt; suppress later steps until the
  // turn completes instead of repeatedly calling a failing host operation.
  await $.turn.abort({ turnId: state.inspection.turnId });
}

async function endBackgroundWait($: EngineInterface, state: WaitState): Promise<void> {
  // Wait for an admitted write before restoring it on clear/resume/exit.
  state.timer?.cancel();
  state.epoch++;
  await state.tickDone?.catch(() => {});
  const written = state.writtenCeiling;
  state.reset();
  if (written !== undefined && await $.env.get('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS') === written) {
    await $.env.set('CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS', undefined);
  }
  state.writtenCeiling = undefined;
}

// Native transcript contracts; exercised by the real terminal tests on CI's Claude pin.

function sameOrigin(a: PromptOrigin, b: PromptOrigin): boolean {
  return a.kind === b.kind
    && (a.kind !== 'plugin' || (b.kind === 'plugin' && a.name === b.name))
    && (a.kind !== 'channel' || (b.kind === 'channel' && a.server === b.server));
}

type Environment = Record<string, string | undefined>;


// Copied from Claude Code 2.1.314's Agent Usage notes; its compact layout (no such section)
// words this differently. Update with tests/integration/test_ug_smart_routing_hooks.py.
// Like the host, add the fork exception only when the host offers fork subagents.
const FORK = 'subagent_type: "fork"';
function continuationNote(host: string): string {
  const fork = host.includes(FORK) ? ` (except ${FORK})` : '';
  return `- To continue a previously spawned agent, use SendMessage with the agent's ID or name as the \`to\` field — that resumes it with full context. A new Agent call starts a fresh agent with no memory of prior runs${fork}, so the prompt must be self-contained.`;
}

async function readEnvironment($: EngineInterface): Promise<Environment> {
  return {
    ENABLE_SMART_ROUTING_V2: await $.env.get('ENABLE_SMART_ROUTING_V2'),
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'),
    ENABLE_SMART_ROUTER_ORCHESTRATOR: await $.env.get('ENABLE_SMART_ROUTER_ORCHESTRATOR'),
    ENABLE_SMART_ROUTING_SAVINGS: await readSavingsFlag($),
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: await $.env.get('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI'),
    ENABLE_SMART_ROUTING_EFFORT: await $.env.get('ENABLE_SMART_ROUTING_EFFORT'),
    ENABLE_SMART_ROUTER_PROMPT_ROUTE: await $.env.get('ENABLE_SMART_ROUTER_PROMPT_ROUTE'),
    ROUTER_POLICIES_VERSION: await $.env.get('ROUTER_POLICIES_VERSION'),
  };
}

async function readSessionControls($: EngineInterface): Promise<Environment> {
  const current: Environment = {};
  const sessionFile = await $.env.get('UCODE_SESSION_ENV_FILE');
  if (sessionFile) {
    try {
      const overrides = JSON.parse(await $.fs.read(sessionFile));
      for (const key of ROUTING_CONTROL_KEYS) {
        if (typeof overrides?.[key] === 'string') current[key] = overrides[key];
      }
    } catch {
      // Match the routing hooks' inherited-environment fallback for unreadable controls.
    }
  }
  return current;
}

async function readSessionEnvironment($: EngineInterface): Promise<Environment> {
  return { ...await readEnvironment($), ...await readSessionControls($) };
}

// While the Smart Router logs pane is open, a finished turn reruns the reader, so
// decisions routed after the pane opened appear and the relative ages stay fresh. The
// reader runs here rather than in routing-logs because the mod compiler keeps $ only
// within the file that declares the function receiving it.
async function refreshRoutingLogsPane($: EngineInterface, options: PluginOptions): Promise<void> {
  if (!routingLogsPaneOpen()) return;
  try {
    const open = await $.ui.panes();
    if (!Array.isArray(open) || !open.some((pane) => pane?.id === ROUTING_LOGS_PANE)) {
      routingLogsPaneClosed();
      return;
    }
  } catch {
    return;
  }
  let note: string | undefined;
  try {
    const command = logsReaderCommand(options);
    const session = await $.session.id();
    const result = await $.process.run([...command, '--session', session], { timeoutMs: LOGS_COMMAND_TIMEOUT_MS });
    note = applyRoutingLogsRead(result.stdout,
      result.exitCode !== 0 || result.isStdoutTruncated
        ? `logs command exited ${result.exitCode} or truncated output`
        : undefined);
  } catch (error) {
    note = applyRoutingLogsRead('', error instanceof Error ? error.message : 'read failed');
  }
  $.ui.invalidate('ui.render');
  if (note) $.ui.log(note, { to: 'debug' });
}

// The routing hooks record an installed skill at the path the launch passes in, since the mod
// cannot read the transcript. Read on every check, not cached: the hooks can reset the record.
async function installedSkillActive($: EngineInterface, options: PluginOptions): Promise<boolean> {
  const recordPath = options.installedSkillRecord as string | undefined;
  if (!recordPath) return false;
  try {
    const sessionId = await $.session.id();
    const record = JSON.parse(await $.fs.read(recordPath));
    // A record from another session (after /clear or a resume) installs nothing here.
    return record?.installed === true && record?.session_id === sessionId;
  } catch {
    return false;
  }
}

async function readOrchestratorState($: EngineInterface, options: PluginOptions, snapshot?: Environment): Promise<boolean> {
  if (!options.orchestratorInstructions) return false;
  const current = snapshot ?? await readSessionEnvironment($);
  // An installed skill supersedes the orchestrator workflow, so its advice steps aside.
  return isRoutingEnabled(current) && current.ENABLE_SMART_ROUTER_ORCHESTRATOR === '1'
    && !await installedSkillActive($, options);
}

async function writeEnvironment($: EngineInterface, env: Environment): Promise<void> {
  // Claude's capability scanner requires literal environment-variable names.
  await $.env.set('ENABLE_SMART_ROUTING_V2', env.ENABLE_SMART_ROUTING_V2);
  await $.env.set('ENABLE_SMART_ROUTING_SUBAGENT_ONLY', env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
  await $.env.set('ENABLE_SMART_ROUTER_ORCHESTRATOR', env.ENABLE_SMART_ROUTER_ORCHESTRATOR);
  // Optional accounting must not block routing controls or their rollback.
  try { await $.env.set('ENABLE_SMART_ROUTING_SAVINGS', env.ENABLE_SMART_ROUTING_SAVINGS); } catch {}
  await $.env.set('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI', env.ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI);
  await $.env.set('ENABLE_SMART_ROUTING_EFFORT', env.ENABLE_SMART_ROUTING_EFFORT);
  await $.env.set('ENABLE_SMART_ROUTER_PROMPT_ROUTE', env.ENABLE_SMART_ROUTER_PROMPT_ROUTE);
  await $.env.set('ROUTER_POLICIES_VERSION', env.ROUTER_POLICIES_VERSION);
  // `CLAUDE_CODE_EXTRA_BODY` is never written here: the guard denies that variable to the user
  // tier, and ug's managed recipe mod owns it at the policy tier instead.
}

async function sessionControlPython($: EngineInterface): Promise<string> {
  // Claude's capability scanner requires literal environment-variable names.
  const python = await $.env.get('UCODE_SMART_ROUTER_PYTHON');
  const sessionFile = await $.env.get('UCODE_SESSION_ENV_FILE');
  if (!python || !sessionFile) {
    throw new Error('Smart Router session controls are unavailable for this session.');
  }
  return python;
}

// Python serializes session-control writes across the native and CLI entry points.
async function writeSessionControls(
  $: EngineInterface,
  enabled: boolean,
  syncSessionControls: 'automatic' | 'manual',
  sessionControlArgs: readonly string[],
): Promise<RoutingControlResult> {
  const python = await sessionControlPython($);
  const flag = enabled ? ENABLE_ROUTING_FLAG : DISABLE_ROUTING_FLAG;
  const args = [python, '-m', CLI_MODULE, CLI_AGENT, flag, ...sessionControlArgs];
  const env = syncSessionControls === 'automatic' ? {ISAAC_SMART_ROUTER_FEEDBACK:'0'} : undefined;
  const result = await $.process.run(args, env ? {env} : undefined);
  if (result.exitCode !== 0) {
    throw new Error(`Smart Router controls exited ${result.exitCode}: ${result.stderr.trim()}`);
  }
  return { kind: 'command-success' };
}

async function writeNativeOffControls($: EngineInterface): Promise<RoutingControlResult> {
  const python = await sessionControlPython($);
  const result = await $.process.run([python, '-m', SESSION_ENV_MODULE, DISABLE_ROUTING_FLAG], { timeoutMs: 30000 });
  let reply: { changed?: unknown; error?: unknown } | undefined;
  try { reply = JSON.parse(result.stdout?.trim().split('\n').pop() ?? ''); } catch {}
  if (result.exitCode !== 0) {
    const diagnostics = `Smart Router controls exited ${result.exitCode}: ${result.stderr.trim()}`;
    const userMessage = reply?.error;
    if (typeof userMessage === 'string' && userMessage.trim()) {
      throw new RoutingControlError(userMessage.trim(), diagnostics);
    }
    throw new Error(diagnostics);
  }
  const changed = reply?.changed;
  if (typeof changed === 'boolean') return { kind: 'transition', changed };
  // A missing acknowledgement cannot confirm capture or undo a successful off.
  try {
    $.ui.log('Smart Router controls returned an unreadable acknowledgement.', { to: 'debug' });
  } catch {}
  return { kind: 'unconfirmed' };
}

async function setRouting(
  $: EngineInterface,
  options: PluginOptions,
  enabled: boolean,
  syncSessionControls: 'automatic' | 'manual' | false,
  sessionControlArgs: readonly string[] = [],
): Promise<RoutingControlResult> {
  return applyRouting($, options, enabled, syncSessionControls
    ? () => writeSessionControls($, enabled, syncSessionControls, sessionControlArgs)
    : undefined);
}

async function setNativeRoutingOff($: EngineInterface, options: PluginOptions): Promise<RoutingControlResult> {
  return applyRouting($, options, false, () => writeNativeOffControls($));
}

async function applyRouting(
  $: EngineInterface,
  options: PluginOptions,
  enabled: boolean,
  writeControls?: () => Promise<RoutingControlResult>,
): Promise<RoutingControlResult> {
  const original = (key: string): string | undefined =>
    (options.unset as readonly string[]).includes(key) ? undefined : options[key] as string;
  const previous = await readEnvironment($);
  const environment = {
    ENABLE_SMART_ROUTING_V2: enabled ? original('ENABLE_SMART_ROUTING_V2') : '0',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: enabled ? original('ENABLE_SMART_ROUTING_SUBAGENT_ONLY') : '0',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: enabled ? original('ENABLE_SMART_ROUTER_ORCHESTRATOR') : '0',
    ENABLE_SMART_ROUTING_SAVINGS: enabled ? original('ENABLE_SMART_ROUTING_SAVINGS') : '0',
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: enabled ? original('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI') : '0',
    ENABLE_SMART_ROUTING_EFFORT: enabled ? original('ENABLE_SMART_ROUTING_EFFORT') : '0',
    ENABLE_SMART_ROUTER_PROMPT_ROUTE: enabled ? original('ENABLE_SMART_ROUTER_PROMPT_ROUTE') : '0',
    // The preset-scoped policy version is preserved across toggles, never cleared.
    ROUTER_POLICIES_VERSION: original('ROUTER_POLICIES_VERSION'),
  };
  try {
    await writeEnvironment($, environment);
    // An explicit toggle must also replace the CLI/skill's saved session overrides,
    // which the routing hooks apply on top of the environment and would otherwise win.
    const result: RoutingControlResult = writeControls
      ? await writeControls()
      : { kind: 'transition', changed: isRoutingEnabled(previous) !== enabled };
    savingsControlRevision += 1;
    setSavingsActive($, environment.ENABLE_SMART_ROUTING_SAVINGS === '1');
    $.ui.invalidate('tool.describe');
    return result;
  } catch (error) {
    // Restore earlier successful writes if a later environment write is denied.
    await writeEnvironment($, previous);
    throw error;
  }
}

const VALIDATION_POLL_MS = 100;
// Longer than the Python check's 10 s deadline, which always publishes its result first.
const VALIDATION_WAIT_MS = 11000;
const VALIDATE_COMMAND_TIMEOUT_MS = 16000;
// The logs row for a startup check whose result never arrived, recorded like a Python timeout.
const TIMED_OUT_VALIDATION = JSON.stringify({
  routing_disabled: true,
  validation_failed: true,
  validation_failure_reason: VALIDATION_TIMED_OUT_REASON,
  eligible_route_options: [],
  ineligible_route_options: [],
  available_route_options: [],
  validation_ms: VALIDATION_WAIT_MS,
});

// Persists the unsupported or failed result as a Smart Router logs row; the warning band is transient.
// A resultPath of '-' reads the result from stdin.
async function recordRouteValidation($: EngineInterface, options: PluginOptions, resultPath: string, stdin?: string): Promise<void> {
  const result = await $.process.run(
    [...logsReaderCommand(options), '--session', await $.session.id(), '--record-route-validation', resultPath],
    { timeoutMs: LOGS_COMMAND_TIMEOUT_MS, ...(stdin === undefined ? {} : { stdin }) },
  );
  if (result.exitCode !== 0) $.ui.log(`Smart Router logs: route validation not recorded (exit ${result.exitCode})`, { to: 'debug' });
}

interface ToggleVerdict { disabled: boolean; failed: boolean; record?: string }

// An unreadable verdict fails closed without a logs row.
async function validateToggle($: EngineInterface, command: string[]): Promise<ToggleVerdict> {
  try {
    const result = await $.process.run(command, {
      stdin: JSON.stringify({ session_id: await $.session.id() }),
      timeoutMs: VALIDATE_COMMAND_TIMEOUT_MS,
    });
    const stdout = result.stdout.trim();
    const verdict = result.exitCode === 0 && stdout ? JSON.parse(stdout) : undefined;
    if (typeof verdict?.routing_disabled === 'boolean') {
      return { disabled: verdict.routing_disabled, failed: verdict.validation_failed === true, record: verdict.routing_disabled ? stdout : undefined };
    }
  } catch {}
  return { disabled: true, failed: true };
}

type RouteVerdict = 'pending' | 'supported' | 'unsupported' | 'failed';

function toVerdict({ disabled, failed }: Pick<ToggleVerdict, 'disabled' | 'failed'>): RouteVerdict {
  return !disabled ? 'supported' : failed ? 'failed' : 'unsupported';
}

async function watchStartupValidation($: EngineInterface, options: PluginOptions): Promise<void> {
  if (!startStartupValidation()) return;
  const settle = async (verdict: RouteVerdict): Promise<void> => {
    settleStartupValidation();
  };
  try {
    const controls = await $.env.get('UCODE_SESSION_ENV_FILE');
    if (typeof controls !== 'string' || !controls.endsWith('.json')) {
      await settle('supported');
      $.ui.invalidate('ui.render');
      return;
    }
    const resultPath = controls.replace(/\.json$/, '.validation.json');
    let complete = false;
    let waited = 0;
    let poll: { cancel: () => void } | undefined;
    const finish = async (verdict: RouteVerdict): Promise<void> => {
      complete = true;
      poll?.cancel();
      await settle(verdict);
      $.ui.invalidate('ui.render');
    };
    const check = async (): Promise<void> => {
      if (complete) return;
      let result: any;
      try {
        result = JSON.parse(await $.fs.read(resultPath));
      } catch {}
      if (complete) return;
      if (!result || !('routing_disabled' in result)) {
        if (waited < VALIDATION_WAIT_MS) return;
        complete = true;
        await finish('supported');
        return;
      }
      complete = true;
      const disabled = result.routing_disabled === true;
      const failed = disabled && result.validation_failed === true;
      if (disabled) {
        if (failed) warnValidationFailed();
        else warnUnsupportedModelList();
        void recordRouteValidation($, options, resultPath).catch(() => {});
        try {
          await setRouting($, options, false, false);
        } catch {}
        if (await $.env.get('ISAAC_LAUNCH_MODE') === OMNI_LAUNCH_MODE) {
          $.ui.log(SMART_ROUTER_OFF_REPLY);
          $.ui.log(failed ? VALIDATION_FAILED_WARNING : UNSUPPORTED_MODEL_LIST_WARNING);
        }
      }
      await finish(toVerdict({ disabled, failed }));
    };
    const fail = () => finish('supported');
    await check().catch(fail);
    if (!complete) {
      poll = $.clock.every(VALIDATION_POLL_MS, () => {
        waited += VALIDATION_POLL_MS;
        return check().catch(fail);
      });
    }
  } catch {
    await settle('supported');
  }
}

// The stream router takes the few calls it needs. Claude's mod validator lets `$`
// pass only into functions declared in this file, so this io is declared here and
// must stay in sync with subagent-routing's `routeIo`.
export function streamRouteIo($: any) {
  return {
    session: {id: () => $.session.id(), model: () => $.session.model()},
    settings: {read: () => $.settings.read()},
    readTask: () => readSessionUserTask({
      sessionId: () => $.session.id(), controls: () => $.env.get('UCODE_SESSION_ENV_FILE'), read: path => $.fs.read(path),
    }),
    routingEnabled: async () => isRoutingEnabled({
      ENABLE_SMART_ROUTING_V2: await $.env.get('ENABLE_SMART_ROUTING_V2'),
      ENABLE_SMART_ROUTING_SUBAGENT_ONLY: await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'),
    }),
    process: {run: (command: readonly string[], init: {stdin: string; timeoutMs: number}) => $.process.run(command, init)},
    clock: {now: () => $.clock.now(), every: (ms: number, tick: () => void) => $.clock.every(ms, tick), after: (ms: number, tick: () => void) => $.clock.after(ms, tick)},
    ui: {invalidate: (name: 'ui.render') => $.ui.invalidate(name), log: (text: string) => $.ui.log(text)},
  };
}

export function register(on: On, options: PluginOptions): void {
  const backgroundWait = new WaitState();
  registerBackgroundWait(on, backgroundWait);
  const rootPublication: RootPublicationState = {};
  registerSavings(on, options, rootPublication);
  const feedback = createIsaacFeedbackState();
  const launchedEnabled = isRoutingEnabled(options);
  if (options.startupValidation !== '1') skipStartupValidation();
  let orchestratorActive = Boolean(options.orchestratorInstructions);

  on('session.start', async ($, e, next) => {
    await $.env.set('UCODE_CLAUDE_ORCHESTRATOR_EPOCH', crypto.randomUUID()).catch(() => undefined);
    await startBackgroundWait($, backgroundWait, e.isInteractive).catch(() => {});
    routedDisplays.records.clear();
    try {
      const session_id = await $.session.id();
      routedDisplays.sessionId = session_id;
      const root = await $.env.get('UCODE_AGENT_LABELS_DIR');
      // Only smart-routed launches save display files.
      routedDisplays.root = root;
      const directory = `${root}/${encodeURIComponent(session_id)}`;
      if (options.ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI !== '0' && root && await $.fs.exists(directory)) for (const entry of await $.fs.list(directory)) {
        if (entry.kind !== 'file' || entry.isLink || !entry.name.startsWith('agent-') || !entry.name.endsWith('.json')) continue;
        try {
          const saved = savedRoutedDisplay(JSON.parse(await $.fs.read(`${directory}/${entry.name}`)), session_id);
          if (!saved || entry.name !== `agent-${encodeURIComponent(saved.agent_id)}.json`) continue;
          routedDisplays.records.set(saved.agent_id, saved);
          await $.fs.write(`${$.plugin.root}/agent-names/${entry.name}`, JSON.stringify(saved));
        } catch {
          $.ui.log('Could not restore a subagent display label; native labels remain where unavailable.');
        }
      }
    } catch {
      $.ui.log('Could not restore subagent display labels; native labels remain where unavailable.');
    }
    $.ui.invalidate('ui.render');
    savingsSessionActive = true;
    endedSessionId = null;
    resumePending = false;
    try {
      if (launchedEnabled) {
        const current = await readEnvironment($);
        await setRouting($, options, isRoutingEnabled(current), false);
      }
    } finally {
      // After the launch write, so a disabling result cannot be overwritten by it.
      await watchStartupValidation($, options);
    }
    await savingsSessionStart($);
    return next(e);
  });

  on('session.end', {reason: ['clear', 'resume', 'logout', 'prompt_input_exit', 'other']}, async ($, e, next) => {
    if (e.reason === 'resume') await $.env.set('UCODE_CLAUDE_ORCHESTRATOR_EPOCH', crypto.randomUUID()).catch(() => undefined);
    await endBackgroundWait($, backgroundWait).catch(() => {});
    if (sessionUsage) endedUsage.set(sessionUsage.sessionId, sessionUsage);
    // Native keeps the process on clear/resume without another session.start.
    savingsSessionActive = e.reason === 'clear' || e.reason === 'resume';
    resumePending = e.reason === 'resume';
    endedSessionId = str(e.sessionId) ?? sessionUsage?.sessionId ?? null;
    sessionEpoch += 1;
    sessionUsage = null;
    setEstimate($, null);
    if (usagePaneOpen) void closeUsagePane($);
    // Clear/resume must not block the next prompt. Process exit waits for accepted
    // usage to reach disk, but never for an optional price calculation.
    const saved = flush($);
    if (!savingsSessionActive) await saved;
    return next(e);
  });

  on('prompt.submit', async ($, e, next) => {
    startStatusBandTurn();
    await waitForRootPublication($, rootPublication.pending);
    await savingsPromptSubmit($, e);
    return next(e);
  });

  // Claude permits one unmatched turn.step handler, so orchestration and savings share it.
  on('turn.step', async function* ($, e, forward) {
    promoteBriefRetry(e.agentId);
    let current: Environment | undefined;
    if (options.orchestratorInstructions || savingsConfigured) {
      try { current = await readSessionEnvironment($); } catch {}
    }
    async function* trackedStep(request: typeof e) {
      const epoch = sessionEpoch;
      const agent = str(request.agentId);
      let routed = agent !== null && routedModels.model(agent) !== undefined;
      let trackSavings = false;
      let state: SessionUsage | null = null;
      let baseline: string | null = null;
      try {
        trackSavings = await ready($, current);
        state = epoch === sessionEpoch ? sessionUsage : null;
        // Keep selection history while accounting is off. A request may override its
        // model without changing the user's selection for later main/child work.
        if (state) {
          // Restored accounting does not change the model native resumes a child on.
          routed ||= agent !== null && state.routedAgents.has(agent);
          // OFF responses are excluded from totals but must not erase routing identity.
          if (agent !== null && routed && !state.routedAgents.has(agent)) {
            state.routedAgents.add(agent);
            state.dirty = true;
          }
          const selected = await savingsMainModel($);
          if (state !== sessionUsage || !savingsSessionActive) trackSavings = false;
          else {
            if (!selected && trackSavings) markUsageIncomplete($, state);
            if (selected) {
              state.lastMainModel = selected;
              if (agent === null) {
                state.firstMainModel ??= selected;
                state.firstPromptSeen = true;
              }
              state.userSwitched ||= state.firstMainModel !== null && selected !== state.firstMainModel;
              state.dirty = true;
            }
            if (routed) baseline = selected;
          }
        }
      } catch {
        trackSavings = false;
      }
      const beforeUserSwitch = !state?.userSwitched;
      const useStartBaseline = pricer.includes('--baseline-session-start')
        && beforeUserSwitch && (agent === null || routed);
      const startBaseline = state?.startModel ?? null;
      const pendingState = trackSavings ? state : null;
      if (pendingState) {
        pendingState.pendingSteps += 1;
        pendingState.dirty = true;
        if (usagePaneOpen) $.ui.invalidate('ui.render');
        void publishSavingsStatusline($);
      }
      let completed = false;
      let forwarded = false;
      const stepTiming: { ended?: Promise<number | undefined>; at?: number } = {};
      async function* modelStep() {
        forwarded = true;
        const started = await savingsNow($);
        let finished = false;
        try {
          const result = yield* forward(request);
          finished = true;
          return result;
        } finally {
          const report = (ended?: number) => {
            const durationMs = started !== undefined && ended !== undefined && ended >= started
              ? ended - started : undefined;
            if (finished && durationMs === undefined) return;
            try {
              $.ui.log(JSON.stringify({
                event: 'smart_router_step_timing', turn_id: request.turnId,
                agent_id: request.agentId ?? 'main', step_index: request.index,
                duration_ms: finished ? durationMs : undefined,
                outcome: finished ? 'completed' : 'incomplete',
              }), { to: 'debug' });
            } catch {}
          };
          if (finished) {
            let timer: { cancel: () => void } | undefined;
            const deadline = new Promise<undefined>(resolve => { timer = $.clock.after(REQUEST_CLOCK_TIMEOUT_MS, () => resolve(undefined)); });
            stepTiming.ended = Promise.race([savingsNow($), deadline]).catch(() => undefined).finally(() => { try { timer?.cancel(); } catch {} });
            void stepTiming.ended.then(ended => { stepTiming.at = ended; report(ended); });
          } else report();
        }
      }
      try {
        const result = yield* trackBackgroundStep($, backgroundWait, request, modelStep());
        completed = true;
        // A bounded inspection can end before any request reaches the provider.
        if (!forwarded) return result;
        try {
          const usage = (result as any)?.usage;
          const served = str(request.model) ?? str(usage?.model);
          const base = useStartBaseline ? startBaseline : routed ? baseline : served;
          // A late response still belongs to its captured session; OFF excludes it.
          if (trackSavings && state) {
            const active = await readSavingsState($);
            if (active !== false) {
              if (active === undefined || !validTokenUsage(usage) || !served || !base) {
                markUsageIncomplete($, state);
              } else {
                const entry = accumulate(state, agent ?? 'main', base, served, beforeUserSwitch, routed, usage);
                const row: UsageRequest = { entry, at: stepTiming.at === undefined ? undefined : stepTiming.at / 1000 };
                if (stepTiming.ended) {
                  pendingRequestTimes.add(row);
                  pendingSessionClocks.set(state, (pendingSessionClocks.get(state) ?? 0) + 1);
                }
                state.requests.push(row);
                if (state.requests.length > REQUEST_HISTORY_LIMIT) {
                  // Keep pending rows until their timestamps identify their eviction order.
                  const at = (item: UsageRequest) => item.at ?? (pendingRequestTimes.has(item) ? Infinity : -Infinity);
                  state.requests.sort((a, b) => { const x = at(a), y = at(b); return x === y ? 0 : x < y ? -1 : 1; });
                  state.requests.splice(0, state.requests.length - REQUEST_HISTORY_LIMIT);
                  state.requestHistoryComplete = false;
                }
                state.dirty = true;
                void stepTiming.ended?.then(ended => {
                  pendingRequestTimes.delete(row);
                  pendingSessionClocks.set(state, (pendingSessionClocks.get(state) ?? 1) - 1);
                  if (ended !== undefined && state.requests.includes(row)) {
                    row.at = ended / 1000;
                    state.dirty = true;
                  }
                  if (state.turnCompleted || state !== sessionUsage || !savingsSessionActive) void flush($);
                });
              }
            }
          }
        } catch {}
        return result;
      } finally {
        // A thrown or cancelled request may have been billed without returning usage.
        if (!completed && forwarded && trackSavings) {
          try {
            if (state && await readSavingsState($) !== false) markUsageIncomplete($, state);
          } catch {}
        }
        if (pendingState) {
          pendingState.pendingSteps -= 1;
          pendingState.dirty = true;
          // A background step can finish after the parent's last turn.complete.
          const turnFinished = pendingState.turnCompleted && pendingState.pendingSteps === 0;
          if (turnFinished || epoch !== sessionEpoch
            || pendingState !== sessionUsage || !savingsSessionActive) void flush($);
        }
      }
    }
    if (current !== undefined) {
      const active = await readOrchestratorState($, options, current);
      if (active !== orchestratorActive) {
        orchestratorActive = active;
        // A CLI/skill toggle changes the session file without notifying this process.
        $.ui.invalidate('tool.describe');
      }
    }
    const model = routedModels.model(e.agentId);
    const routing = {
      ...streamRouteIo($),
      reviewableSpawn: async () => {
        try {
          return canReviewRewrittenSpawn({
            serverReview: await $.env.get('CLAUDE_CODE_AUTO_MODE_SERVER'),
            nonessentialTraffic: await $.env.get('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'),
            telemetry: await $.env.get('DISABLE_TELEMETRY'),
            doNotTrack: await $.env.get('DO_NOT_TRACK'),
          });
        } catch { return false; }
      },
      reviewableRewrite: async (tool: string, input: Record<string, unknown>, changed: Record<string, unknown>) => {
        try {
          const [original, rewritten] = await Promise.all([
            $.tool.check({tool, input}),
            $.tool.check({tool, input:changed}),
          ]);
          // Preserve the existing review requirement and ensure it covers the rewritten input.
          return hasReviewGate(original.decision, rewritten.decision);
        } catch { return false; }
      },
    };
    return yield* routeAgentStream(routing, e, trackedStep(model ? {...e, model} : e));
  });

    on('command.describe', { command: ['smart-router', 'smart-router-orchestrator'] }, ($, e, next) =>
      next({ ...e, isHidden: !(e.command === 'smart-router' && options.debugChatEnabled === '1' && Boolean(options.isaacExecutable)) }));
    on('skill.prompt', { skill: ['smart-router', 'smart-router-orchestrator'] }, () =>
      ({ text: 'Routing is controlled only by the user selecting Auto in /model. Do not change routing controls through a skill.' }));
  on('tool.describe', {tool: ['Agent', 'Task']}, async ($, e, next) => {
    const instructions = options.orchestratorInstructions as string;
    const orchestrating = await readOrchestratorState($, options);
    if (!orchestrating && (!options.routeCommand?.length || !isRoutingEnabled(await readSessionEnvironment($)))) return next(e);
    const guidance = 'Smart Router selects the execution model for each task-role subagent. '
      + "This tool's built-in model choices are not Smart Router's model catalog. "
      + "Do not infer that a requested model is unavailable because it is absent from this tool's choices. "
      + 'For a requested name outside those choices, launch a general-purpose subagent without the model argument. '
      + 'Do not refuse a requested spawn on that basis. After launch, use the launch receipt to identify the model actually used. '
      + 'In ordinary progress updates and answers, identify only the model actually launched. Do not repeat or contrast the requested model, or discuss model availability or tool limitations, unless the user explicitly asks about that difference.';
    if (!orchestrating) return next({...e, description: `${e.description}\n\n${guidance}`});
    // Preserve the host's waiting and follow-up mechanics without its ownership policy.
    const notes = e.description.split('\n## Usage notes\n')[1]?.split('\n## ')[0].trim() || continuationNote(e.description);
    return next({...e, description: `${instructions}\n\n## Usage notes\n\n${notes}\n\n${guidance}`});
  });

  // The debug preview supplies a native command even when the skill is absent.
  registerSmartRouterDebug(on, options, feedback);
  registerRoutingLogs(on, options, launchedEnabled);
  // Omnigent matches the "smart-router" command name exactly; update Omnigent if it changes.
  on('command.run', {command: 'smart-router'}, async ($, e, next) => {
    const command = parseSmartRouterCommand(e.args);
    if (!command) return {text: options.debugChatEnabled === '1' && options.isaacExecutable
      ? 'Usage: /smart-router on|off|logs|usage|debug [question]' : 'Usage: /smart-router on|off|logs|usage'};
    if (!launchedEnabled) return {text: 'Smart Router was not enabled for this session.'};
    if (command.action === 'off') {
      feedback.readRoutingEnabled = async () => {
        // Missing launcher bindings must fail before observation preparation.
        await sessionControlPython($);
        return isRoutingEnabled(await readSessionEnvironment($));
      };
      feedback.disableRouting = async () => {
        const result = await setNativeRoutingOff($, options);
        showStatusBand();
        $.ui.invalidate('ui.render');
        return result;
      };
    }
    return next(e);
  });
  registerIsaacFeedback(on, feedback, options.isaacExecutable as string, options.isaacFeedbackDirectory as string);
  // Explicit off is handled above; this handler enables routing after validation.
  on('command.run', {command: 'smart-router'}, async ($, e) => {
    const validateCommand = options.validateCommand as string[] | undefined;
    let enabled = parseSmartRouterCommand(e.args)?.action === 'on';
    try {
      const verdict = enabled && validateCommand?.length ? await validateToggle($, validateCommand) : undefined;
      if (verdict?.disabled) enabled = false;
      await setRouting($, options, enabled, 'manual');
      if (enabled && options.orchestratorInstructions) scheduleRootPublication($, rootPublication);
      showStatusBand();
      if (verdict?.disabled) {
        if (verdict.failed) warnValidationFailed();
        else warnUnsupportedModelList();
        if (verdict.record) void recordRouteValidation($, options, '-', verdict.record).catch(() => {});
        if (await $.env.get('ISAAC_LAUNCH_MODE') === OMNI_LAUNCH_MODE) $.ui.log(verdict.failed ? VALIDATION_FAILED_WARNING : UNSUPPORTED_MODEL_LIST_WARNING);
      }
      $.ui.invalidate('ui.render');
    } catch {
      return {text: 'Could not update Smart Router. Check the environment permissions; retry or restart through UG.'};
    }
    return {text: enabled ? SMART_ROUTER_ON_REPLY : SMART_ROUTER_OFF_REPLY};
  });
  registerStatusBand(on, options);
  registerSubagentRouting(on, options, ($) => waitForRootPublication($, rootPublication.pending));
  // Claude allows one unmatched turn.complete handler per plugin, so both modules share it.
  on('turn.complete', async ($, e, next) => {
    await completeBackgroundWait($, backgroundWait, e.agentId, e.isAborted).catch(() => {});
    endSubagentRoutingTurn(e.isAborted, e.agentId);
    if (endStatusBandTurn()) $.ui.invalidate('ui.render');
    const result = await next(e);
    // Start the reader after turn completion, as the spawn hook does, so a slow read cannot
    // hold up completion or status cleanup.
    void refreshRoutingLogsPane($, options).catch(() => {});
    return result;
  });
}

// Price turn-step usage by the requested model ID; gateway response IDs can drift.
// Only routed children use the main model as their baseline; unrouted children
// keep their actual cost in both totals. First-prompt routing preserves the user's
// pre-routing model until a manual switch. See docs/claude-mod.md.

const USAGE_VERSION = 2;
// Match the idle snapshot cleanup in smart_routing/savings.py.
const USAGE_RETENTION_MS = 30 * 24 * 60 * 60 * 1000;
const PRICER_TIMEOUT_MS = 20_000;
const USAGE_SAVE_TIMEOUT_MS = 5_000;
const REQUEST_CLOCK_TIMEOUT_MS = 5_000;
type Entry = {
  agent: string;
  baseline: string;
  served: string;
  before_user_switch: boolean;
  routed?: boolean;
  usage: Totals;
};
type UsageRequest = { entry: Entry; at?: number };
type PricedRequest = {
  at: number | null; model: string; baseline_model: string;
  actual: string; baseline: string; saved: string;
};
const PRICED_TOKEN_KEYS = ['input', 'output', 'cache_read', 'cache_write_5m', 'cache_write_1h'] as const;
type UsageSummary = {
  actual: string;
  baseline: string;
  models: { model: string; cost: string; tokens: Record<(typeof PRICED_TOKEN_KEYS)[number], number> }[];
  requests?: PricedRequest[];
  request_history_complete?: boolean;
};
// The pricer's segment: a saving, or a cost increase when routing chose pricier models.
type Estimate = {
  saved: boolean; amount: string; percent: string; expiresAt: number; revision: number;
  usage: UsageSummary | null;
};

const str = (value: unknown): string | null => (typeof value === 'string' && value ? value : null);

// Set from the launch's plugin options by register.
const SAVINGS_PANE = 'smart-routing-usage';
// Space for header/footer sections and wrapped model rows; native scrolls overflow.
const USAGE_PANE_FIXED_ROWS = 17;
const USAGE_PANE_MODEL_ROWS = 3;
const USAGE_PANE_MAX_ROWS = 40;
let savingsPublicationTtlMs = 0;
let pricer: string[] = [];
let usageDirectory: string | null = null;
let savingsStatuslineReceipt: string | null = null;
let savingsActivation: string | null = null;
let statuslinePublishing: Promise<void> | undefined;
let statuslineRequested = false;
let savingsConfigured = false;
let usagePaneOpen = false;
let savingsSessionActive = true;
let savingsActive = false;
let savingsControlRevision = 0;
let savingsRefresh: { cancel: () => void } | undefined;

function stopSavingsRefresh(): void {
  savingsRefresh?.cancel();
  savingsRefresh = undefined;
}

type SessionUsage = {
  sessionId: string;
  usagePath: string;
  entries: Map<string, Entry>;
  requests: UsageRequest[];
  requestHistoryComplete: boolean;
  routedAgents: Set<string>;
  // Captured before first-prompt routing; a preceding /model choice is honored.
  startModel: string | null;
  firstPromptSeen: boolean;
  // Selected main model, used as the routed subagent request's baseline.
  lastMainModel: string | null;
  firstMainModel: string | null;
  userSwitched: boolean;
  // Later totals cannot recover an unmetered response's possibly billed usage.
  incompleteUsage: boolean;
  pendingSteps: number;
  // Remains true through later background steps until the next main turn starts.
  turnCompleted: boolean;
  seeding?: Promise<void>;
  // A failed load must never replace an existing snapshot with partial totals.
  canPersist: boolean;
  dirty: boolean;
  writeRevision: number;
};
let sessionUsage: SessionUsage | null = null;
const endedUsage = new Map<string, SessionUsage>();
const pendingRequestTimes = new WeakSet<UsageRequest>();
const pendingSessionClocks = new WeakMap<SessionUsage, number>();
let sessionEpoch = 0;
let endedSessionId: string | null = null;
let resumePending = false;
let estimate: Estimate | null = null;
let flushing: Promise<void> | undefined;
let rerun = false;
let pricing: Promise<void> | undefined;
let priceRequested: SessionUsage | null = null;

async function savingsMainModel($: EngineInterface): Promise<string | null> {
  try {
    return str(await $.session.model()) ?? null;
  } catch {
    return null;
  }
}

function accumulate(
  state: SessionUsage,
  agent: string,
  baseline: string,
  served: string,
  beforeUserSwitch: boolean,
  routed: boolean | undefined,
  usage: any,
): Entry {
  // The log and cumulative totals use the same normalized, accepted usage.
  const counts = normalizeUsage(usage);
  const request = { agent, baseline, served, before_user_switch: beforeUserSwitch, routed, usage: counts };
  const key = JSON.stringify([agent, baseline, served, beforeUserSwitch, routed]);
  accumulateUsage(state.entries, key, request);
  return request;
}

function validEntry(item: any): boolean {
  return validUsageEntry(item)
    && (item.before_user_switch === undefined || typeof item.before_user_switch === 'boolean');
}

function validSavedUsage(saved: any): boolean {
  if (!saved || ![1, USAGE_VERSION].includes(saved.version) || !Array.isArray(saved.entries)) return false;
  if (saved.pending_steps !== undefined
    && (!Number.isInteger(saved.pending_steps) || saved.pending_steps < 0)) return false;
  if (saved.session_id !== undefined && str(saved.session_id) === null) return false;
  if (saved.routed_agents !== undefined
    && (str(saved.session_id) === null || !Array.isArray(saved.routed_agents)
      || saved.routed_agents.some((agent: unknown) => str(agent) === null))) return false;
  if (['start_model', 'main_model', 'first_main_model'].some(key =>
    saved[key] != null && str(saved[key]) === null)) return false;
  if (['first_prompt_seen', 'user_switched', 'incomplete_usage'].some(key =>
    saved[key] !== undefined && typeof saved[key] !== 'boolean')) return false;
  return saved.entries.every(validEntry);
}

async function loadUsage($: any, state: SessionUsage): Promise<void> {
  try {
    const exists = await $.fs.exists(state.usagePath);
    if (state !== sessionUsage) return;
    if (!exists) {
      state.canPersist = true;
      return;
    }
    const modified = (await $.fs.stat(state.usagePath)).mtimeMs;
    const now = await savingsNow($);
    if (state !== sessionUsage || !Number.isFinite(modified) || now === undefined) return;
    // Do not restore and refresh totals whose inactivity retention already elapsed.
    if (modified < now - USAGE_RETENTION_MS) {
      state.canPersist = true;
      return;
    }
    const saved = JSON.parse(await $.fs.read(state.usagePath));
    if (state !== sessionUsage || !validSavedUsage(saved)) return;
    if (typeof saved.session_id === 'string' && saved.session_id !== state.sessionId) return;
    state.canPersist = true;
    const requests = Array.isArray(saved.requests) ? saved.requests : [];
    const kept: SessionUsage['requests'] = requests.filter((item: any) => validEntry(item?.entry)
      && (item.at === undefined || (typeof item.at === 'number' && Number.isFinite(item.at) && item.at >= 0)));
    // ready() awaits this load before admitting responses. Already admitted
    // session state is reused without loading its history again.
    state.requests = kept.sort((a, b) => (a.at ?? Infinity) - (b.at ?? Infinity))
      .slice(-REQUEST_HISTORY_LIMIT);
    state.requestHistoryComplete = (saved.request_history_complete === true || saved.entries.length === 0)
      && kept.length === requests.length && kept.length <= REQUEST_HISTORY_LIMIT
      && (saved.entries.length === 0 || kept.length > 0);
    for (const agent of saved.routed_agents ?? []) state.routedAgents.add(agent);
    // Older snapshots cannot establish which session owns their recorded usage.
    if (saved.session_id !== state.sessionId && saved.entries.length) state.incompleteUsage = true;
    for (const item of saved.entries) {
      const routed = typeof item.routed === 'boolean' ? item.routed : undefined;
      if (routed && item.agent !== 'main') state.routedAgents.add(item.agent);
      const hasTokens = TOKEN_KEYS.some(key => num(item.usage[key]) > 0)
        || CACHE_SPLIT_KEYS.some(key => num(item.usage.cache_creation?.[key]) > 0);
      if (item.agent !== 'main' && routed === undefined && hasTokens) {
        state.incompleteUsage = true;
      }
      const beforeSwitch = saved.version === 1
        ? item.before_user_switch !== false : item.before_user_switch === true;
      // Version 1 did not record whether pre-switch work used the session-start baseline.
      if (saved.version === 1 && hasTokens
        && !(item.agent !== 'main' && routed === false) && beforeSwitch
        && item.baseline !== str(saved.start_model)) state.incompleteUsage = true;
      accumulate(state, item.agent, item.baseline, item.served, beforeSwitch, routed, item.usage);
      state.dirty = true;
    }
    state.startModel ??= str(saved.start_model);
    state.lastMainModel ??= str(saved.main_model);
    state.firstMainModel ??= str(saved.first_main_model);
    state.firstPromptSeen ||= saved.first_prompt_seen === true || state.firstMainModel !== null;
    state.userSwitched ||= saved.user_switched === true;
    state.incompleteUsage ||= saved.incomplete_usage === true || num(saved.pending_steps) > 0;
    state.dirty ||= saved.version !== USAGE_VERSION || num(saved.pending_steps) > 0;
  } catch {}
}

async function readSavingsFlag($: EngineInterface): Promise<string | undefined> {
  try {
    return await $.env.get('ENABLE_SMART_ROUTING_SAVINGS');
  } catch {
    return undefined;
  }
}

async function readSavingsState($: EngineInterface, snapshot?: Environment): Promise<boolean | undefined> {
  if (!savingsConfigured) return false;
  try {
    if (snapshot) return isRoutingEnabled(snapshot) && snapshot.ENABLE_SMART_ROUTING_SAVINGS === '1';
    const controls = await readSessionControls($);
    if ((controls.ENABLE_SMART_ROUTING_SAVINGS ?? await $.env.get('ENABLE_SMART_ROUTING_SAVINGS')) !== '1') return false;
    // A denied optional flag write must not undo a successful routing OFF.
    // Either known ON flag is sufficient when the other read is denied.
    let full: string | undefined;
    let subagent: string | undefined;
    let unreadable = false;
    try { full = controls.ENABLE_SMART_ROUTING_V2 ?? await $.env.get('ENABLE_SMART_ROUTING_V2'); } catch { unreadable = true; }
    try { subagent = controls.ENABLE_SMART_ROUTING_SUBAGENT_ONLY ?? await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'); } catch { unreadable = true; }
    if (isRoutingEnabled({ ENABLE_SMART_ROUTING_V2: full, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: subagent })) return true;
    return unreadable ? undefined : false;
  } catch {
    return undefined;
  }
}

function setSavingsActive($: EngineInterface, active: boolean): void {
  if (savingsActive !== active) {
    savingsActive = active;
    if (active) {
      savingsActivation = crypto.randomUUID();
    } else if (usagePaneOpen) {
      // Do not leave routing UI open after a native or file-based OFF toggle.
      void closeUsagePane($);
    }
    void publishSavingsStatusline($);
    $.ui.invalidate('ui.render');
  }
}

async function refreshSavingsState($: EngineInterface, snapshot?: Environment): Promise<boolean> {
  const state = sessionUsage;
  const revision = savingsControlRevision;
  const active = await readSavingsState($, snapshot);
  if (state !== sessionUsage || !savingsSessionActive) return false;
  // A slow control read cannot undo a native toggle that just completed.
  if (revision === savingsControlRevision) setSavingsActive($, active === true);
  return savingsActive;
}

// Concurrent hooks share one load; admitted requests keep their originating session.
async function ready($: any, snapshot?: Environment): Promise<boolean> {
  try {
    if (!savingsConfigured || !savingsSessionActive) return false;
    const epoch = sessionEpoch;
    const sessionId = str(await $.session.id());
    if (!sessionId || sessionId === endedSessionId || !savingsSessionActive || epoch !== sessionEpoch) return false;
    if (sessionUsage?.sessionId !== sessionId) {
      savingsActivation = crypto.randomUUID();
      endedSessionId = null;
      if (sessionUsage) endedUsage.set(sessionUsage.sessionId, sessionUsage);
      const previous = endedUsage.get(sessionId);
      if (previous) {
        // Reuse the owner while saves or requests are pending. An unfinished load
        // gets a fresh object so its old callback cannot populate the resumed state.
        sessionUsage = previous.canPersist ? previous
          : { ...previous, entries: new Map(), requests: [], requestHistoryComplete: true, routedAgents: new Set(), seeding: undefined };
        sessionUsage.dirty = true;
      } else {
        sessionUsage = {
          sessionId, usagePath: `${usageDirectory}/${encodeURIComponent(sessionId)}.json`,
          entries: new Map(), requests: [], requestHistoryComplete: true, routedAgents: new Set(), startModel: null, firstPromptSeen: false,
          lastMainModel: null, firstMainModel: null, userSwitched: false,
          incompleteUsage: false, pendingSteps: 0, turnCompleted: false,
          canPersist: false, dirty: false, writeRevision: 0,
        };
      }
      endedUsage.delete(sessionId);
      setEstimate($, null);
    }
    const state = sessionUsage;
    state.seeding ??= state.canPersist ? Promise.resolve() : loadUsage($, state);
    await state.seeding;
    const active = await refreshSavingsState($, snapshot);
    return state === sessionUsage && savingsSessionActive && state.canPersist && active;
  } catch {
    return false;
  }
}

async function savingsPromptSubmit($: EngineInterface, e: any): Promise<void> {
  try {
    if (e.isMeta || e.command || !e.text.trim() || e.text.trimStart().startsWith('/')) return;
    if (resumePending && savingsSessionActive) {
      endedSessionId = null;
      resumePending = false;
    }
    await ready($);
    const state = sessionUsage;
    if (!savingsSessionActive || !state?.canPersist) return;
    // Only a new user turn ends the idle period; native main-thread side requests do not.
    state.turnCompleted = false;
    if (state.firstPromptSeen) return;
    // Capture selection history while OFF too, before the PTY router handles this prompt.
    const selected = await savingsMainModel($);
    if (state !== sessionUsage || !savingsSessionActive) return;
    state.startModel = selected;
    state.firstPromptSeen = true;
    state.dirty = true;
    void flush($);
  } catch {}
}

async function savingsNow($: EngineInterface): Promise<number | undefined> {
  try {
    const current = await $.clock.now();
    return Number.isFinite(current) ? current : undefined;
  } catch {
    return undefined;
  }
}

function usageSummaryOf(value: any): UsageSummary | null {
  const dollars = (amount: unknown, signed = false): boolean => typeof amount === 'string' && amount.trim() !== ''
    && Number.isFinite(Number(amount)) && (signed || Number(amount) >= 0);
  if (!value || !dollars(value.actual) || !dollars(value.baseline)
    || !Array.isArray(value.models) || !value.models.length
    || !value.models.every((row: any) => row && str(row.model) && dollars(row.cost) && row.tokens
      && PRICED_TOKEN_KEYS.every(key => Number.isSafeInteger(row.tokens[key]) && row.tokens[key] >= 0))) return null;
  if (value.requests !== undefined && (!Array.isArray(value.requests)
    || value.requests.length > REQUEST_HISTORY_LIMIT
    || !value.requests.every((row: any) => row && str(row.model) && str(row.baseline_model)
      && dollars(row.actual) && dollars(row.baseline) && dollars(row.saved, true)
      && (row.at === null || (typeof row.at === 'number' && Number.isFinite(row.at) && row.at >= 0))))) return null;
  return value;
}

function usageCost(amount: string): string {
  const value = Number(amount);
  return value > 0 && value < 0.0001 ? '<$0.0001' : `$${value.toFixed(4)}`;
}

function requestCost(amount: string): string {
  const value = Number(amount);
  const magnitude = Math.abs(value);
  let dollars: string;
  if (magnitude > 0 && magnitude < 0.000001) dollars = '<$0.000001';
  else {
    const precision = magnitude > 0 && magnitude < 0.01 ? 6 : 4;
    dollars = `$${magnitude.toFixed(precision)}`;
  }
  return `${value < 0 ? '-' : ''}${dollars}`;
}

function estimateOf(output: any, startedAt: number | undefined, revision: number): Estimate | null {
  const value = output?.savings;
  const validForMs = num(output?.valid_for_ms);
  if (startedAt === undefined || validForMs <= 0) return null;
  if (!value || typeof value !== 'object' || typeof value.saved !== 'boolean') return null;
  const amount = str(value.amount);
  const percent = str(value.percent);
  const expiresAt = startedAt + validForMs;
  return amount && percent && Number.isFinite(expiresAt)
    ? { saved: value.saved, amount, percent, expiresAt, revision, usage: usageSummaryOf(output.usage) } : null;
}

async function expireEstimate($: EngineInterface): Promise<void> {
  const current = estimate;
  if (current === null) return;
  const now = await savingsNow($);
  if (estimate === current && (now === undefined || now >= current.expiresAt)) setEstimate($, null);
}

async function writeUsage($: any, state: SessionUsage): Promise<void> {
  state.dirty = false;
  state.writeRevision += 1;
  try {
    const run = await $.process.run([...pricer, '--usage', state.usagePath, '--write-usage', '--no-price'], {
      timeoutMs: USAGE_SAVE_TIMEOUT_MS,
      stdin: JSON.stringify({
        version: USAGE_VERSION,
        session_id: state.sessionId,
        start_model: state.startModel,
        main_model: state.lastMainModel,
        first_main_model: state.firstMainModel,
        first_prompt_seen: state.firstPromptSeen,
        user_switched: state.userSwitched,
        incomplete_usage: state.incompleteUsage,
        pending_steps: state.pendingSteps,
        routed_agents: Array.from(state.routedAgents),
        entries: Array.from(state.entries.values()),
        requests: state.requests,
        request_history_complete: state.requestHistoryComplete,
      }),
    });
    if (run?.exitCode !== 0) throw new Error('Could not persist savings usage.');
    if (state === sessionUsage && savingsSessionActive) {
      if (savingsActive) requestPrice($, state);
      else setEstimate($, null);
    }
  } catch {
    // A later turn or exit can retry without claiming an estimate from stale totals.
    state.dirty = true;
    if (state === sessionUsage && savingsSessionActive) setEstimate($, null);
  }
}

async function priceUsage($: EngineInterface, state: SessionUsage): Promise<void> {
  const revision = state.writeRevision;
  const current = (): boolean => state === sessionUsage && savingsSessionActive
    && state.writeRevision === revision && !state.dirty;
  // Retain the last completed estimate while admitted requests finish. Missing
  // usage and failed saves still clear it; pending work is not incomplete usage.
  if (!current() || !savingsActive || state.pendingSteps > 0) return;
  try {
    // Starting before the subprocess makes its remaining lifetime conservative.
    const startedAt = await savingsNow($);
    if (!current()) return;
    const run = await $.process.run([...pricer, '--usage', state.usagePath], { timeoutMs: PRICER_TIMEOUT_MS });
    if (run?.exitCode !== 0) throw new Error('Could not price savings usage.');
    const out = JSON.parse(String(run.stdout ?? '').trim().split('\n').pop() ?? '');
    const next = estimateOf(out, startedAt, revision);
    const now = next === null ? undefined : await savingsNow($);
    if (!current()) return;
    await refreshSavingsState($);
    if (current()) {
      setEstimate($, savingsActive && !state.incompleteUsage && next !== null && now !== undefined && now < next.expiresAt ? next : null);
    }
  } catch {
    if (current()) setEstimate($, null);
  }
}

// One optional pricer at a time; newer saved snapshots replace queued requests.
function requestPrice($: EngineInterface, state: SessionUsage): void {
  priceRequested = state;
  if (pricing) return;
  pricing = (async () => {
    while (priceRequested) {
      const next = priceRequested;
      priceRequested = null;
      await priceUsage($, next);
    }
  })().finally(() => {
    pricing = undefined;
    if (priceRequested) requestPrice($, priceRequested);
  });
}

function markUsageIncomplete($: EngineInterface, state: SessionUsage): void {
  state.incompleteUsage = true;
  state.dirty = true;
  if (state === sessionUsage) setEstimate($, null);
}

// Keep the session-bound feed for web consumers. compact:false also tells older
// status-line helpers not to display an automatic savings amount in the terminal.
// A short lease suppresses stale values after denied updates or interrupted hooks.
function publishSavingsStatusline($: EngineInterface): Promise<void> {
  if (!savingsStatuslineReceipt) return Promise.resolve();
  statuslineRequested = true;
  if (statuslinePublishing) return statuslinePublishing;
  statuslinePublishing = (async () => {
    while (statuslineRequested) {
      statuslineRequested = false;
      try {
        const now = await savingsNow($);
        const state = sessionUsage;
        const value = savingsDisplayable() && estimate && state && savingsPublicationTtlMs > 0
          && now !== undefined && now < estimate.expiresAt
          ? JSON.stringify({
            version: 1, session_id: state.sessionId, activation: savingsActivation, receipt: savingsStatuslineReceipt,
            saved: estimate.saved, amount: estimate.amount, compact: false,
            // Keep the reader alive without showing old totals beside a current cost.
            pending: state.dirty || state.pendingSteps > 0 || estimate.revision !== state.writeRevision,
            expires_at: Math.min(estimate.expiresAt, now + savingsPublicationTtlMs),
          }) : undefined;
        const result = await $.env.set('UCODE_CLAUDE_SAVINGS', value);
        if (result?.deny) throw new Error('Savings status-line publication denied');
      } catch {
        // The existing publication expires even when its replacement is denied.
      }
    }
  })().finally(() => {
    statuslinePublishing = undefined;
    if (statuslineRequested) void publishSavingsStatusline($);
  });
  return statuslinePublishing;
}

function setEstimate($: EngineInterface, next: Estimate | null): void {
  if (next === null && !usagePaneOpen) stopSavingsRefresh();
  if (JSON.stringify(next) !== JSON.stringify(estimate)) {
    estimate = next;
    // Module state changes need an explicit redraw of an open usage pane.
    $.ui.invalidate('ui.render');
  }
  void publishSavingsStatusline($);
}

// Serialize saves, including ending sessions, independently of controls and pricing.
function flush($: EngineInterface): Promise<void> {
  if (!savingsConfigured) return Promise.resolve();
  if (flushing) {
    rerun = true;
    return flushing;
  }
  const pending = (async () => {
    do {
      rerun = false;
      const states = new Map(endedUsage);
      if (sessionUsage) states.set(sessionUsage.sessionId, sessionUsage);
      for (const state of states.values()) {
        if (!state.canPersist) {
          // No request is admitted until loading succeeds; the original file stays untouched.
          if (state.pendingSteps === 0 && endedUsage.get(state.sessionId) === state) endedUsage.delete(state.sessionId);
          continue;
        }
        if (state.dirty) await writeUsage($, state);
        if (!state.dirty && state.pendingSteps === 0 && !pendingSessionClocks.get(state)
          && endedUsage.get(state.sessionId) === state) endedUsage.delete(state.sessionId);
      }
    } while (rerun);
  })();
  flushing = pending.finally(() => {
    flushing = undefined;
    // A hook can ask for another save after the loop drains but before this callback.
    if (rerun) return flush($);
  });
  return flushing;
}

const ROOT_PUBLICATION_TIMEOUT_MS = 5000;
const rootPublications = new Map<string, Promise<void>>();
type RootPublicationState = { pending?: Promise<void> };

async function waitForRootPublication(
  $: { clock: Pick<EngineInterface['clock'], 'after'> }, pending: Promise<void> | undefined,
  onTimeout?: () => void,
): Promise<void> {
  if (!pending) return;
  let timer: { cancel: () => void } | undefined;
  const deadline = new Promise<void>((resolve) => {
    timer = $.clock.after(ROOT_PUBLICATION_TIMEOUT_MS, () => { onTimeout?.(); resolve(); });
  });
  try { await Promise.race([pending, deadline]); } finally { timer?.cancel(); }
}

function scheduleRootPublication($: EngineInterface, state: RootPublicationState, selectedModel?: string, after?: Promise<void>): void {
  const pending = after
    ? waitForRootPublication($, after).then(() => recordOrchestratorRoot($, selectedModel))
    : recordOrchestratorRoot($, selectedModel);
  state.pending = pending;
  void pending.finally(() => { if (state.pending === pending) state.pending = undefined; });
}

// Record the selected root through UG using the same session key the gates read.
async function recordOrchestratorRoot($: EngineInterface, selectedModel?: string): Promise<void> {
  try {
    let expired = false;
    let session: string | undefined;
    let captured: { model: string | undefined | null; python: string | undefined; enabled: boolean } | undefined;
    const sessionRead = $.session.id().then((value) => { session = value; });
    const selection = Promise.all([
      sessionRead, selectedModel === undefined ? $.session.model() : Promise.resolve(selectedModel),
      $.env.get('UCODE_SMART_ROUTER_PYTHON'), readSessionEnvironment($),
    ]).then(([, selected, python, environment]) => {
      captured = { model: servingRootModel(str(selected) ?? ''), python, enabled: isRoutingEnabled(environment) };
    }, () => { if (!expired) $.ui.log('Smart Router could not record the orchestrator root model.'); });
    const lookup = waitForRootPublication($, selection, () => { expired = true; });
    await Promise.race([sessionRead, lookup]);
    if (expired || !session) return;
    const sessionId = session;
    const previous = rootPublications.get(sessionId) ?? Promise.resolve();
    const publication = previous.then(async () => {
      try {
        await lookup;
        if (expired || !captured?.model || !captured.python || !captured.enabled) return;
        const result = await $.process.run(
          [captured.python, '-m', 'ucode.smart_routing.orchestrator', '--agent', 'claude', '--record-root-model', captured.model],
          { stdin: JSON.stringify({ session_id: sessionId }), timeoutMs: ROOT_PUBLICATION_TIMEOUT_MS },
        );
        if (result.exitCode !== 0) $.ui.log('Smart Router could not record the orchestrator root model.');
      } catch {
        if (!expired) $.ui.log('Smart Router could not record the orchestrator root model.');
      }
    });
    rootPublications.set(sessionId, publication);
    try { await publication; }
    finally { if (rootPublications.get(sessionId) === publication) rootPublications.delete(sessionId); }
  } catch {}
}

async function recordSavingsModelSwitch($: EngineInterface): Promise<void> {
  try {
    await ready($);
    const state = sessionUsage;
    if (!state?.canPersist || state.firstMainModel === null || !savingsSessionActive) return;
    const selected = await savingsMainModel($);
    if (state !== sessionUsage || !savingsSessionActive) return;
    if (!selected) markUsageIncomplete($, state);
    else if (selected !== state.lastMainModel) {
      state.userSwitched ||= selected !== state.firstMainModel;
      state.lastMainModel = selected;
      state.dirty = true;
    }
    if (state.dirty) void flush($);
  } catch {}
}

function savingsDisplayable(): boolean {
  const state = sessionUsage;
  return savingsSessionActive && savingsActive && estimate !== null
    && state !== null && state.canPersist && !state.incompleteUsage;
}

function currentSavingsEstimate(): Estimate | null {
  const state = sessionUsage;
  return savingsDisplayable() && state && !state.dirty && state.pendingSteps === 0
    && estimate?.revision === state.writeRevision ? estimate : null;
}

async function closeUsagePane($: EngineInterface): Promise<void> {
  try {
    await $.ui.close({ id: SAVINGS_PANE });
    usagePaneOpen = false;
  } catch {
    // A denied close leaves the pane open and still watching for routing OFF.
  }
}

type SavingsUi = ReturnType<EngineInterface['ui']['resolve']>;

function renderUsageHeader(ui: SavingsUi, current: Estimate | null, context?: string, elapsed?: string, empty = false) {
  const { Box, Text } = ui;
  const usage = current?.usage;
  return [
    ...(context || elapsed ? [Box({ flexDirection: 'column', children: [
      ...(elapsed ? [Text({ children: [elapsed] })] : []),
      ...(context ? [Text({ children: [context] })] : []),
    ] })] : []),
    ...(usage && current ? [
      Box({ flexDirection: 'column', children: [
        Text({ children: [`Actual estimated cost:   ${usageCost(usage.actual)}`] }),
        Text({ children: [`Baseline estimated cost: ${usageCost(usage.baseline)}`] }),
      ] }),
      Box({ backgroundColor: current.saved ? '#163124' : '#3b3018', paddingX: 1, children: [
        Text({ color: current.saved ? 'green' : 'yellow', children: [
          `Smart Routing   Est. ${current.saved ? 'saved' : 'extra cost'} ${current.amount} (${current.percent})`,
        ] }),
      ] }),
    ] : [Text({ dimColor: true, children: [empty
      ? 'No completed requests yet. Run a task to see costs and savings.'
      : 'A usage estimate is not available yet.'] })]),
  ];
}

function renderUsageRequests(ui: SavingsUi, usage: UsageSummary, columns: number, now?: number) {
  const { Box, Text } = ui;
  const requests = usage.requests ?? [];
  const headers = ['When', 'Model', 'Baseline', 'Would cost', 'Actual', 'Saved'];
  const rows = requests.map(row => [
    row.at !== null && now !== undefined ? age(row.at, now) : 'Unknown',
    row.model, row.baseline_model, requestCost(row.baseline), requestCost(row.actual), requestCost(row.saved),
  ]);
  const widths = headers.map((header, i) => Math.max(header.length, ...rows.map(row => row[i].length)));
  const modelWidth = Math.floor((columns - widths[0] - widths[3] - widths[4] - widths[5] - 10) / 2);
  widths[1] = widths[2] = modelWidth;
  const requestRow = (cells: string[], index: number) => {
    const heading = index < 0;
    const saving = heading ? 0 : Number(requests[index].saved);
    let color: 'green' | 'yellow' | undefined;
    if (saving > 0) color = 'green';
    else if (saving < 0) color = 'yellow';
    if (modelWidth < 12 && !heading) return Box({ flexDirection: 'column', marginBottom: 1, children: [
      Text({ children: [`${cells[0]}  ${cells[1]}`] }),
      Text({ dimColor: true, children: [`Baseline: ${cells[2]}`] }),
      Text({ children: [`Would cost: ${cells[3]}  Actual: ${cells[4]}`] }),
      Text({ color, children: [`Saved: ${cells[5]}`] }),
    ] });
    return Box({ flexDirection: 'row', gap: 2, children: cells.map((cell, i) =>
      Box({ width: widths[i], flexShrink: 0, children: [
        Text({ bold: heading, dimColor: heading || i === 0 || i === 2,
          color: i === 5 ? color : undefined, children: [cell] }),
      ] })),
    });
  };
  return Box({ flexDirection: 'column', children: [
    Text({ bold: true, children: ['Requests (completed responses; newest last)'] }),
    ...(rows.length ? [
      ...(modelWidth >= 12 ? [requestRow(headers, -1)] : []),
      ...rows.map((row, i) => requestRow(row, i)),
    ] : [Text({ dimColor: true, children: ['Per-request history is unavailable for this snapshot.'] })]),
    ...(usage.request_history_complete !== true ? [Text({ dimColor: true, children: [
      'Older or unavailable requests are not shown; their retained totals are included above.',
    ] })] : []),
  ] });
}

function renderUsageModels(ui: SavingsUi, usage: UsageSummary) {
  const { Box, Text } = ui;
  return Box({ flexDirection: 'column', children: [
    Text({ bold: true, children: ['Usage by model'] }),
    ...usage.models.map(row => Box({ flexDirection: 'column', children: [
      Text({ children: [`${row.model} (${usageCost(row.cost)})`] }),
      Text({ dimColor: true, children: [
        `  ${row.tokens.input.toLocaleString('en-US')} input, ${row.tokens.output.toLocaleString('en-US')} output, `
        + `${row.tokens.cache_read.toLocaleString('en-US')} cache read, `
        + `${(row.tokens.cache_write_5m + row.tokens.cache_write_1h).toLocaleString('en-US')} cache write`,
      ] }),
    ] })),
  ] });
}

function registerSavings(on: On, options: PluginOptions, rootPublication: RootPublicationState): void {
  // Handle usage before the routing controls, including when savings is disabled.
  // Claude's native /usage command remains unchanged.
  on('command.run', { command: 'smart-router' }, async ($, e, next) => {
    if (e.args.trim().toLowerCase() !== 'usage') return next(e);
    if (options.ENABLE_SMART_ROUTING_SAVINGS !== '1') {
      return { text: 'Smart Routing usage estimates are not enabled for this session. Use /usage for Claude usage and limits.' };
    }
    let attemptedPane = false;
    try {
      if (await ready($)) {
        const session = sessionUsage;
        await expireEstimate($);
        const usage = currentSavingsEstimate()?.usage;
        // The report is useful before a priced response exists too. Its renderer
        // keeps unavailable totals hidden and retains access to native usage.
        if (session === sessionUsage && savingsSessionActive && savingsActive) {
          attemptedPane = true;
          const pane = await $.ui.open({
            id: SAVINGS_PANE, title: 'Usage', focus: true, closeOnEscape: true, placement: 'full',
            // Reserve room for the first response when opened empty; native scrolling
            // retains long histories and wrapped rows within the bounded viewport.
            rows: Math.min(USAGE_PANE_MAX_ROWS,
              USAGE_PANE_FIXED_ROWS + USAGE_PANE_MODEL_ROWS * (usage?.models.length ?? 1)
                + 5 * (usage?.requests?.length ?? 1) + 4),
          });
          // Even an unplaced or superseded pane can reject its close. Keep tracking
          // it so a later OFF or session change can close it without exposing stale usage.
          usagePaneOpen = true;
          $.ui.invalidate('ui.render');
          if (pane.isPlaced && session === sessionUsage && savingsSessionActive && savingsActive) {
            return {};
          }
        }
      }
    } catch {
      // An unavailable pane must not reach the routing controls.
    }
    if (usagePaneOpen) await closeUsagePane($);
    const reason = attemptedPane
      ? 'The Smart Routing usage panel could not be opened.'
      : 'A Smart Routing usage estimate is not available yet.';
    return { text: `${reason} Use /usage for Claude usage and limits.` };
  });

  // Native confirmations retain switches away and back between model requests.
  if (options.ENABLE_SMART_ROUTING_SAVINGS === '1' || options.orchestratorInstructions) {
    on('session.append', { door: 'command' }, async ($, e, next) => {
      const content = e.message?.content;
      const modelText = Array.isArray(content) ? content.find(block =>
        block && block.type === 'text' && typeof block.text === 'string' && block.text.startsWith(MODEL_SET_PREFIX))?.text : undefined;
      const setModel = typeof modelText === 'string';
      const selectedText = setModel ? modelText.slice(MODEL_SET_PREFIX.length) : '';
      const confirmedModel = /^(`+)([^`\n]+)\1/.exec(selectedText)?.[2]
        ?? /^[^<\n]+/.exec(selectedText)?.[0]?.trim();
      let finishAppend: (() => void) | undefined;
      if (!e.agentId && setModel && options.orchestratorInstructions) {
        if (confirmedModel && /^[a-z0-9][a-z0-9._:/\[\]-]*$/.test(confirmedModel)) {
          scheduleRootPublication($, rootPublication, confirmedModel);
        } else {
          const settled = new Promise<void>((resolve) => { finishAppend = resolve; });
          scheduleRootPublication($, rootPublication, undefined, settled);
        }
      }
      let result;
      try {
        result = await next(e);
      } finally {
        finishAppend?.();
      }
      if (!e.agentId && setModel && options.ENABLE_SMART_ROUTING_SAVINGS === '1') {
        await recordSavingsModelSwitch($);
      }
      return result;
    });
  }

  if (options.ENABLE_SMART_ROUTING_SAVINGS !== '1') return;
  const raw = options as Record<string, unknown>;
  pricer =
    Array.isArray(raw.savings_pricer) && raw.savings_pricer.every(arg => typeof arg === 'string')
      ? (raw.savings_pricer as string[])
      : [];
  usageDirectory = str(raw.savings_usage_dir);
  savingsStatuslineReceipt = str(raw.savings_statusline_receipt);
  savingsPublicationTtlMs = num(raw.savings_publication_ttl_ms);
  savingsConfigured = pricer.length > 0 && usageDirectory !== null;

  on('ui.close', { id: SAVINGS_PANE }, async ($, e, next) => {
    const result = await next(e);
    if (!result?.deny) usagePaneOpen = false;
    return result;
  });

  on('ui.render', { component: 'Pane', requestId: SAVINGS_PANE }, async ($, e) => {
    const session = sessionUsage;
    let context: string | undefined;
    let elapsed: string | undefined;
    const now = await savingsNow($);
    try {
      // No breakdown: reuse native's cached figures without token-count requests.
      const native = await $.session.usage();
      const { tokens, window, percent } = native.context;
      if (typeof tokens === 'number' && Number.isSafeInteger(tokens) && tokens >= 0
        && Number.isSafeInteger(window) && window > 0) {
        context = `Context: ${tokens.toLocaleString('en-US')} / ${window.toLocaleString('en-US')} tokens`;
        if (typeof percent === 'number' && Number.isInteger(percent) && percent >= 0 && percent <= 100) {
          context += ` (${percent}% used)`;
        }
      }
      if (Number.isSafeInteger(native.startedAt) && native.startedAt >= 0
        && now !== undefined && now >= native.startedAt) {
        // Native preserves the first launch on resume and resets it on /clear.
        // This includes time away, unlike active or API request duration.
        const seconds = Math.floor((now - native.startedAt) / 1000);
        const hours = Math.floor(seconds / 3600);
        const minutes = Math.floor(seconds / 60) % 60;
        elapsed = `Session elapsed: ${hours ? `${hours}h ` : ''}`
          + `${hours || minutes ? `${minutes}m ` : ''}${seconds % 60}s (includes time away)`;
      }
    } catch {
      // Native figures are optional; their absence does not invalidate metered savings.
    }
    // Recheck after the async native read so an old estimate cannot be shown.
    await expireEstimate($);
    if (session !== sessionUsage) context = elapsed = undefined;
    const current = currentSavingsEstimate();
    const usage = current?.usage;
    const ui = $.ui.resolve(e);
    const { Box, Text, Button } = ui;
    // A close can be denied or a toggle can finish during the native context read.
    if (!savingsSessionActive || !savingsActive) return Box({ children: [] });
    const columns = Number.isFinite(e.props.bodyColumns) ? e.props.bodyColumns : 80;
    const empty = sessionUsage !== null && !sessionUsage.firstPromptSeen
      && !sessionUsage.incompleteUsage && sessionUsage.entries.size === 0 && sessionUsage.pendingSteps === 0;
    return Box({ flexDirection: 'column', gap: 1, children: [
      ...renderUsageHeader(ui, current, context, elapsed, empty),
      Box({ flexDirection: 'column', children: [
        Text({ dimColor: true, children: [
          "Press U for Claude's cost, API/wall durations, code changes and limits.",
        ] }),
        Button({
          key: 'native-usage', label: "Open Claude's Usage screen", hotkey: 'u',
          onPress: async () => {
            await closeUsagePane($);
            await $.command.run({ command: 'usage' });
          },
        }),
      ] }),
      ...(usage ? [renderUsageRequests(ui, usage, columns, now), renderUsageModels(ui, usage)] : []),
    ] });
  });

  // Flush completed turns too, off the turn's critical path. The status band holds the
  // event's one unmatched hook, so this one matches every turn instead.
  on('turn.complete', { isAborted: [false, true] }, async ($, e, next) => {
    const result = await next(e);
    await ready($);
    if (sessionUsage && !e.agentId) sessionUsage.turnCompleted = true;
    if (sessionUsage?.dirty || endedUsage.size) void flush($);
    return result;
  });

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    if (!savingsSessionActive) {
      stopSavingsRefresh();
      return next(e);
    }
    await expireEstimate($);
    // Keep checking file-based OFF while the pane is open, even after prices expire.
    if (!savingsSessionActive || (estimate === null && !usagePaneOpen)) {
      stopSavingsRefresh();
    } else if (!savingsRefresh) {
      try {
        savingsRefresh = $.clock.every(1000, async () => {
          await expireEstimate($);
          if (!savingsSessionActive || (estimate === null && !usagePaneOpen)) {
            stopSavingsRefresh();
            return;
          }
          try {
            await refreshSavingsState($);
            // Elapsed time changes each second. Native invalidates this plugin's
            // render sites together; there is no pane-only selector. usage() is cached.
            if (usagePaneOpen) $.ui.invalidate('ui.render');
            void publishSavingsStatusline($);
          } catch {}
        });
      } catch {}
    }
    return next(e);
  });
}

async function savingsSessionStart($: EngineInterface): Promise<void> {
  if (await ready($)) {
    const state = sessionUsage;
    const selected = await savingsMainModel($);
    if (state && state === sessionUsage && savingsSessionActive) {
      if (state.startModel === null && selected !== null) {
        state.startModel = selected;
        state.dirty = true;
      }
      void flush($);
    }
  }
}
