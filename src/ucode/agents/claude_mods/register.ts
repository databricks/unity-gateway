import type { EngineInterface, On, PluginOptions, PromptOrigin } from 'claude-code';
import { WaitState, registerBackgroundWait } from './background-wait.ts';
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
  statusBandTakesPriority,
  warnUnsupportedModelList,
  warnValidationFailed,
} from './smart-routing-status.ts';
import { endSubagentRoutingTurn, registerSubagentRouting, routeAgentStream, routedDisplays, routedModels, savedRoutedDisplay } from './subagent-routing.ts';
import {
  CLI_AGENT,
  MODEL_SET_PREFIX,
  MODEL_KEPT_PREFIX,
  CLI_MODULE,
  DISABLE_ROUTING_FLAG,
  ENABLE_ROUTING_FLAG,
  envBool,
  SMART_ROUTER_OFF_REPLY,
  SMART_ROUTER_ON_REPLY,
  OMNI_LAUNCH_MODE,
  UNSUPPORTED_MODEL_LIST_WARNING,
  VALIDATION_FAILED_WARNING,
  VALIDATION_TIMED_OUT_REASON,
} from './constants.ts';
import { createIsaacFeedbackState, offFeedbackRequired, parseSmartRouterCommand, registerIsaacFeedback } from './isaac-feedback.ts';
import { isRoutingEnabled } from './routing-state.ts';
import {
  AUTO_RETRY_HINT,
  LOGS_COMMAND_TIMEOUT_MS,
  ROUTING_LOGS_PANE,
  applyRoutingLogsRead,
  logsReaderCommand,
  registerRoutingLogs,
  routingLogsPaneClosed,
  routingLogsPaneOpen,
} from './routing-logs.ts';
import { AUTO_CONFIRMATION, AUTO_MAIN_TITLE, autoTarget, formatAutoConfirmation, isStaticAuto, resolveAutoModel, sameAutoTarget, type AutoPicker } from './auto-model.ts';

// Shared helpers stay here: 2.1.290 cannot validate EngineInterface parameters
// across imports. Engine calls inside inline event handlers are supported.
const GRACE_MS = 60_000;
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
    if (!id && state.inspection && (!state.active || state.stoppingInspection || ++state.inspection.steps > MAX_INSPECTION_STEPS)) {
      try { await stopInspection($, state); }
      catch { state.stopObserving(); }
      // An absent result makes native skip this hook and forward the request.
      // Finish the cancelled step explicitly without consuming its model stream.
      return { turnId: request.turnId, index: request.index, answer: '', toolUses: [] };
    }
    while (true) {
      const result = await stream.next();
      if (result.done) return result.value;
      if (['text', 'thinking', 'tool', 'input'].includes(result.value.kind)) state.progress(id);
      yield result.value;
    }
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
      $.ui.log('Background supervision stopped; the native wait limit still applies.');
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
  if (state.inspection && now - state.inspection.started >= GRACE_MS) {
    await stopInspection($, state);
  }
  if (state.idleSince === undefined) return;
  // A waiting parent is healthy while its own child is still working. Other
  // branches and running ancestors retain their independent inactivity deadlines.
  const delegated = new Set(agents.filter(a => running.has(a.id)).map(a => a.parentId));
  const waiting = new Set(agents.filter(a => a.status === 'waiting').map(a => a.id));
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
    + 'This inspection has at most two parent model steps and 60 seconds; the native finite wait limit remains active.';
  void $.prompt.submit({ text: state.inspectionText }).catch(() => {});
}

async function completeBackgroundWait($: EngineInterface, state: WaitState, agentId: string | undefined, aborted: boolean): Promise<void> {
  if (agentId) { state.progress(agentId); return; }
  const stoppedInspection = state.stoppingInspection;
  state.stoppingInspection = false;
  state.inspection = undefined;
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
const MODEL_SWITCH_RETRY = /^The model changed while you were confirming; pick again(?:$|<)/;
const MODEL_SWITCH_CANCELLED = /^(?:Model switch cancelled(?:$|<)|Model switch to .+ was blocked by a PreModelSwitch hook)/;
// Two instruction lines, eight visible options and the overflow count.
const AUTO_MODELS_PANE = {id:'auto-models', title:AUTO_MAIN_TITLE, rows:11, closeOnEscape:true} as const;
const MODEL_COMMAND_ECHO = /^(<command-name>\/model<\/command-name>\s*<command-message>model<\/command-message>\s*<command-args>)([^<]+)(<\/command-args>)$/;

function sameOrigin(a: PromptOrigin, b: PromptOrigin): boolean {
  return a.kind === b.kind
    && (a.kind !== 'plugin' || (b.kind === 'plugin' && a.name === b.name))
    && (a.kind !== 'channel' || (b.kind === 'channel' && a.server === b.server));
}

type Environment = Record<string, string | undefined>;
async function selectedModel($: EngineInterface, auto: AutoPicker): Promise<string> {
  return resolveAutoModel(auto, await $.session.model());
}

async function entryMainModel($: EngineInterface, auto: AutoPicker): Promise<string> {
  const current = await selectedModel($, auto);
  if (isStaticAuto(auto, current) && auto.variant) return auto.variant;
  const row = auto.models.find(row => row.model === current || row.autoModel === current);
  if (row) return row.model;
  const settings = await $.settings.read();
  const usage = await $.session.usage();
  const equivalent = auto.models.find(row => sameAutoTarget(auto, current, row.autoModel, settings.modelOverrides, usage.context?.window));
  return equivalent?.model ?? await mainModel($, auto);
}

async function mainModel($: EngineInterface, auto: AutoPicker): Promise<string> {
  const awaitModel = await selectedModel($, auto);
  if (isStaticAuto(auto, awaitModel) && auto.variant) return auto.variant;
  const active = auto.models.find((row) => row.autoModel === awaitModel);
  if (active) return active.model;
  const saved = await $.store.get(auto.storeKey);
  return auto.models.find((row) => row.model === saved)?.model ?? auto.mainModel;
}

async function autoSelected($: EngineInterface, auto: AutoPicker): Promise<boolean> {
  const selected = await selectedModel($, auto);
  return auto.models.some((row) => row.autoModel === selected);
}

async function customAutoRow($: EngineInterface, auto: AutoPicker, model: string): Promise<void> {
  const row = auto.models.find((row) => row.model === model)!;
  // The static catalog's Auto row is the only Auto identity native selects.
  await $.env.set('ANTHROPIC_CUSTOM_MODEL_OPTION', auto.staticModel ?? row.autoModel);
  await $.env.set('ANTHROPIC_CUSTOM_MODEL_OPTION_NAME', 'Auto');
  await $.env.set('ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION', auto.description);
}

// Static-catalog mode keeps native on the catalog's single Auto row and holds the
// main model here. A per-model alias selected natively (saved by an earlier
// version, or a resumed session) still counts as Auto with that main model.
async function initStaticVariant($: EngineInterface, auto: AutoPicker): Promise<void> {
  const selected = await selectedModel($, auto);
  const legacy = isStaticAuto(auto, selected) ? undefined : auto.models.find(row => row.autoModel === selected);
  if (legacy) {
    auto.variant = legacy.model;
    return;
  }
  if (auto.variant) return;
  const saved = auto.preferSaved ? await $.store.get(auto.storeKey) : undefined;
  auto.variant = auto.models.find(row => row.model === saved)?.model ?? auto.mainModel;
}

type RouteVerdict = 'pending' | 'supported' | 'unsupported' | 'failed';
// Auto routes unless the route validation rejects or fails; the verdict is kept for later Auto picks.
type RoutingSyncState = {
  model?: string;
  failedModel?: string;
  verdict: RouteVerdict;
  queue?: Promise<void>;
  turnActive: boolean;
  sessionActive: boolean;
  selectionGeneration: number;
  fallback?: number;
  fallbackCommand?: {model: string; generation: number};
  internalModels: string[];
  dismissChooser: () => void;
  deferFallback: () => boolean;
};
type ManualOffRequest = {autoModel: string; manualModel: string; phase: 'restoring' | 'feedback' | 'committing'};
type AutoSaveRequest = {
  model: string;
  baseline: string;
  phase: 'running' | 'waiting' | 'saving';
  confirmation?: 'accepted' | 'cancelled';
  finish: () => Promise<void>;
};
// `picked` is a person choosing Auto again; `validated` is a new route validation verdict.
// Syncs run one at a time, so an older sync can never write after a newer one.
function syncAutoRouting(
  $: EngineInterface,
  options: PluginOptions,
  auto: AutoPicker,
  state: RoutingSyncState,
  change?: 'picked' | 'validated',
): Promise<void> {
  const sync = (state.queue ?? Promise.resolve()).then(() => applyAutoRouting($, options, auto, state, change));
  state.queue = sync.catch(() => {});
  return sync;
}

async function applyAutoRouting(
  $: EngineInterface,
  options: PluginOptions,
  auto: AutoPicker,
  state: RoutingSyncState,
  change?: 'picked' | 'validated',
): Promise<void> {
  let model: string | undefined;
  try {
    model = await selectedModel($, auto);
    // A new verdict or Auto pick retries an update that failed for this model.
    if (model === state.failedModel && !change) return;
    const selected = await autoSelected($, auto);
    const picked = selected && (change === 'picked' || model !== state.model);
    // Choosing Auto is the retry for a failed check, which routes like a pending one.
    const command = options.validateCommand as string[] | undefined;
    const rerun = change !== 'validated' && picked && state.verdict === 'failed' && !!command?.length;
    const enabled = selected && (rerun || state.verdict === 'supported' || state.verdict === 'pending');
    const current = isRoutingEnabled(await readSessionEnvironment($));
    // Fresh Auto controls start OFF. Initialize the process too, even when
    // the control file already agrees with a native manual-model selection.
    if (state.model === undefined || current !== enabled || (change === 'validated' && !enabled)) {
      const syncMode = !enabled && (state.verdict === 'unsupported' || state.verdict === 'failed') ? 'automatic' : 'manual';
      await setRouting($, options, enabled, syncMode);
    }
    if (!enabled && (state.verdict === 'unsupported' || state.verdict === 'failed')) {
      state.dismissChooser();
      await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
    }
    const retried = change === 'picked' && selected && state.verdict !== 'supported';
    if (change === 'validated' || retried || model !== state.model || current !== enabled) {
      showStatusBand(state.model !== undefined);
      if (selected && state.verdict === 'unsupported') warnUnsupportedModelList();
      if (selected && state.verdict === 'failed' && change === 'validated') warnValidationFailed();
      $.ui.invalidate('ui.render');
    }
    state.model = model;
    state.failedModel = undefined;
    if (enabled) state.fallback = undefined;
    if (selected && !enabled && (state.verdict === 'unsupported' || state.verdict === 'failed')) {
      state.fallback = state.selectionGeneration;
      if (!state.turnActive) scheduleAutoFallback($, auto, state);
    }
    // Starts after this sync's writes, so a fast verdict is never overwritten.
    if (rerun) void revalidateAutoRouting($, options, auto, state, command!)
      .catch(() => settleAutoValidation($, options, auto, state, 'failed'));
  } catch (error) {
    state.failedModel = model;
    const guidance = state.verdict === 'unsupported' || state.verdict === 'failed'
      ? 'Restart ug claude to retry.'
      : AUTO_RETRY_HINT;
    $.ui.toast(`Could not update Smart Routing: ${String(error)}. ${guidance}`);
  }
}

// Kept when a host description has no Usage notes section, so continuation stays native.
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
    ENABLE_SMART_ROUTER_AUTO_MODE: await $.env.get('ENABLE_SMART_ROUTER_AUTO_MODE'),
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: await $.env.get('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI'),
  };
}

async function readSessionControls($: EngineInterface): Promise<Environment> {
  const current: Environment = {};
  const sessionFile = await $.env.get('UCODE_SESSION_ENV_FILE');
  if (sessionFile) {
    try {
      const overrides = JSON.parse(await $.fs.read(sessionFile));
      for (const key of [
        'ENABLE_SMART_ROUTING_V2',
        'ENABLE_SMART_ROUTING_SUBAGENT_ONLY',
        'ENABLE_SMART_ROUTER_ORCHESTRATOR',
        'ENABLE_SMART_ROUTING_SAVINGS',
        'ENABLE_SMART_ROUTER_AUTO_MODE',
        'ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI',
      ]) {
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

async function readOrchestratorState($: EngineInterface, options: PluginOptions, snapshot?: Environment): Promise<boolean> {
  if (!options.orchestratorInstructions) return false;
  const current = snapshot ?? await readSessionEnvironment($);
  return isRoutingEnabled(current) && current.ENABLE_SMART_ROUTER_ORCHESTRATOR === '1';
}

async function writeEnvironment($: EngineInterface, env: Environment): Promise<void> {
  // Claude's capability scanner requires literal environment-variable names.
  await $.env.set('ENABLE_SMART_ROUTING_V2', env.ENABLE_SMART_ROUTING_V2);
  await $.env.set('ENABLE_SMART_ROUTING_SUBAGENT_ONLY', env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY);
  await $.env.set('ENABLE_SMART_ROUTER_ORCHESTRATOR', env.ENABLE_SMART_ROUTER_ORCHESTRATOR);
  // Optional accounting must not block routing controls or their rollback.
  try { await $.env.set('ENABLE_SMART_ROUTING_SAVINGS', env.ENABLE_SMART_ROUTING_SAVINGS); } catch {}
  await $.env.set('ENABLE_SMART_ROUTER_AUTO_MODE', env.ENABLE_SMART_ROUTER_AUTO_MODE);
  await $.env.set('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI', env.ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI);
  // `CLAUDE_CODE_EXTRA_BODY` is never written here: the guard denies that variable to the user
  // tier, and ug's managed recipe mod owns it at the policy tier instead.
}

// The session-control file stays Python's to write: the CLI validates it and replaces it
// atomically. The mod only requests the toggle it just applied to the environment.
async function writeSessionControls(
  $: EngineInterface,
  enabled: boolean,
  syncSessionControls: 'automatic' | 'manual',
  sessionControlArgs: readonly string[],
): Promise<void> {
  // Claude's capability scanner requires literal environment-variable names.
  const python = await $.env.get('UCODE_SMART_ROUTER_PYTHON');
  const sessionFile = await $.env.get('UCODE_SESSION_ENV_FILE');
  if (!python || !sessionFile) {
    throw new Error('Smart Router session controls are unavailable for this session.');
  }
  const flag = enabled ? ENABLE_ROUTING_FLAG : DISABLE_ROUTING_FLAG;
  const args = [python, '-m', CLI_MODULE, CLI_AGENT, flag, ...sessionControlArgs];
  const result = await $.process.run(args, syncSessionControls === 'automatic'
    ? {env:{ISAAC_SMART_ROUTER_FEEDBACK:'0'}} : undefined);
  if (result.exitCode !== 0) {
    throw new Error(`Smart Router controls exited ${result.exitCode}: ${result.stderr.trim()}`);
  }
}

async function setRouting(
  $: EngineInterface,
  options: PluginOptions,
  enabled: boolean,
  syncSessionControls: 'automatic' | 'manual' | false,
  sessionControlArgs: readonly string[] = [],
): Promise<void> {
  const original = (key: string): string | undefined =>
    (options.unset as readonly string[]).includes(key) ? undefined : options[key] as string;
  const previous = await readEnvironment($);
  const environment = {
    ENABLE_SMART_ROUTING_V2: enabled ? original('ENABLE_SMART_ROUTING_V2') : '0',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: enabled ? original('ENABLE_SMART_ROUTING_SUBAGENT_ONLY') : '0',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: enabled ? original('ENABLE_SMART_ROUTER_ORCHESTRATOR') : '0',
    ENABLE_SMART_ROUTING_SAVINGS: enabled ? original('ENABLE_SMART_ROUTING_SAVINGS') : '0',
    ENABLE_SMART_ROUTER_AUTO_MODE: original('ENABLE_SMART_ROUTER_AUTO_MODE'),
    ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: enabled ? original('ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI') : '0',
  };
  try {
    await writeEnvironment($, environment);
    // An explicit toggle must also replace the CLI/skill's saved session overrides,
    // which the routing hooks apply on top of the environment and would otherwise win.
    if (syncSessionControls) {
      await writeSessionControls($, enabled, syncSessionControls, sessionControlArgs);
    }
    savingsControlRevision += 1;
    setSavingsActive($, environment.ENABLE_SMART_ROUTING_SAVINGS === '1');
    $.ui.invalidate('tool.describe');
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

function toVerdict({ disabled, failed }: Pick<ToggleVerdict, 'disabled' | 'failed'>): RouteVerdict {
  return !disabled ? 'supported' : failed ? 'failed' : 'unsupported';
}

async function settleAutoValidation(
  $: EngineInterface,
  options: PluginOptions,
  auto: AutoPicker,
  state: RoutingSyncState,
  verdict: RouteVerdict,
): Promise<void> {
  state.verdict = verdict;
  if (verdict === 'unsupported') markModelListUnsupported();
  settleStartupValidation();
  await syncAutoRouting($, options, auto, state, 'validated');
}

async function revalidateAutoRouting(
  $: EngineInterface,
  options: PluginOptions,
  auto: AutoPicker,
  state: RoutingSyncState,
  command: string[],
): Promise<void> {
  state.verdict = 'pending';
  holdStatusBand();
  $.ui.invalidate('ui.render');
  const verdict = await validateToggle($, command);
  if (verdict.record) void recordRouteValidation($, options, '-', verdict.record).catch(() => {});
  await settleAutoValidation($, options, auto, state, toVerdict(verdict));
}

// Auto applies every verdict through the routing sync, so a pick or switch before the
// result follows it, and a missing result fails closed.
async function watchStartupValidation(
  $: EngineInterface,
  options: PluginOptions,
  auto: AutoPicker | undefined,
  state: RoutingSyncState,
): Promise<void> {
  if (!startStartupValidation()) return;
  const settle = async (verdict: RouteVerdict): Promise<void> => {
    if (auto) await settleAutoValidation($, options, auto, state, verdict);
    else settleStartupValidation();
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
        if (auto) void recordRouteValidation($, options, '-', TIMED_OUT_VALIDATION).catch(() => {});
        await finish(auto ? 'failed' : 'supported');
        return;
      }
      complete = true;
      const disabled = result.routing_disabled === true;
      const failed = disabled && result.validation_failed === true;
      if (disabled) {
        // Auto shows the warning only while Auto is selected.
        if (!auto) {
          if (failed) warnValidationFailed();
          else warnUnsupportedModelList();
        }
        void recordRouteValidation($, options, resultPath).catch(() => {});
        try {
          await setRouting($, options, false, false);
        } catch {}
        if (!auto && await $.env.get('ISAAC_LAUNCH_MODE') === OMNI_LAUNCH_MODE) {
          $.ui.log(SMART_ROUTER_OFF_REPLY);
          $.ui.log(failed ? VALIDATION_FAILED_WARNING : UNSUPPORTED_MODEL_LIST_WARNING);
        }
      }
      await finish(toVerdict({ disabled, failed }));
    };
    const fail = () => finish(auto ? 'failed' : 'supported');
    await check().catch(fail);
    if (!complete) {
      poll = $.clock.every(VALIDATION_POLL_MS, () => {
        waited += VALIDATION_POLL_MS;
        return check().catch(fail);
      });
    }
  } catch {
    await settle(auto ? 'failed' : 'supported');
  }
}

async function runInternalModel($: EngineInterface, internalModels: string[], model: string) {
  internalModels.push(model);
  try {
    return await $.command.run({command:'model', args:model});
  } catch (error) {
    const index = internalModels.indexOf(model);
    if (index >= 0) internalModels.splice(index, 1);
    throw error;
  }
}

function scheduleAutoFallback($: EngineInterface, auto: AutoPicker, state: RoutingSyncState): void {
  $.clock.after(0, async () => {
    try {
      const generation = state.fallback;
      if (generation === undefined || !state.sessionActive || state.turnActive || state.deferFallback()
        || (state.verdict !== 'unsupported' && state.verdict !== 'failed')) return;
      const selected = await autoSelected($, auto);
      const model = await mainModel($, auto);
      if (state.fallback !== generation || state.selectionGeneration !== generation || !selected || !state.sessionActive || state.turnActive || state.deferFallback()
        || (state.verdict !== 'unsupported' && state.verdict !== 'failed')) return;
      state.fallback = undefined;
      const label = auto.models.find(row => row.model === model)?.label ?? model;
      $.ui.log(state.verdict === 'unsupported'
        ? `Smart Routing is unavailable for this session's models. Switching to ${label}.`
        : `Smart Router couldn't be reached. Switching to ${label}.`);
      const command = {model, generation};
      state.fallbackCommand = command;
      try {
        await runInternalModel($, state.internalModels, model);
        const current = await selectedModel($, auto);
        if (state.sessionActive && state.selectionGeneration === generation) state.model = current;
      } finally {
        if (state.fallbackCommand === command) state.fallbackCommand = undefined;
      }
    } catch (error) {
      $.ui.toast(`Could not leave Auto: ${String(error)}. Select a model in /model.`);
    }
  });
}

export function register(on: On, options: PluginOptions): void {
  const backgroundWait = new WaitState();
  registerBackgroundWait(on, backgroundWait);
  const auto: AutoPicker | undefined = options.ENABLE_SMART_ROUTER_AUTO_MODE === '1' && options.autoPicker ? JSON.parse(options.autoPicker as string) : undefined;
  registerSavings(on, options, auto);
  const internalModels: string[] = [];
  const routingSync: RoutingSyncState = {
    verdict: options.startupValidation === '1' ? 'pending' : 'supported',
    turnActive: false, sessionActive: true, selectionGeneration: 0, internalModels, dismissChooser: dismissAutoChooser,
    deferFallback: () => manualOffRequest !== undefined,
  };
  type MainModelChooser = {
    key: string;
    options?: {value:string; label:string}[];
    choose?: (model: string) => Promise<void>;
  };
  let chooserGeneration = 0;
  let pendingChooser: MainModelChooser | undefined;
  let reopenChooser: (() => Promise<void>) | undefined;
  let awaitingModelChoice = false;
  let switchingAuto = false;
  let manualOffRequest: ManualOffRequest | undefined;
  let autoSave: AutoSaveRequest | undefined;
  let publicAutoEcho: { model: string; args: string; origin: PromptOrigin } | undefined;
  // The main model a public /model command enters the static Auto row with.
  let modelRequest: { entry: string; retry: boolean; baseline: string } | undefined;
  let pendingSelection: { cancel: () => void } | undefined;
  let pendingManualOff: { cancel: () => void } | undefined;
  const feedback = createIsaacFeedbackState();
  const launchedEnabled = isRoutingEnabled(options);
  if (options.startupValidation !== '1') skipStartupValidation();
  let orchestratorActive = Boolean(options.orchestratorInstructions);

  function clearAutoSave(): void {
    autoSave = undefined;
    switchingAuto = false;
  }

  function resetChooser(): void {
    pendingManualOff?.cancel();
    pendingManualOff = undefined;
    pendingChooser = undefined;
    awaitingModelChoice = false;
    modelRequest = undefined;
    manualOffRequest = undefined;
    clearAutoSave();
  }

  function autoUnavailable(): boolean {
    return routingSync.verdict === 'unsupported' || routingSync.verdict === 'failed';
  }

  function dismissAutoChooser(): void {
    pendingSelection?.cancel();
    pendingSelection = undefined;
    pendingChooser = undefined;
    awaitingModelChoice = false;
    clearAutoSave();
  }

  on('session.start', async ($, e, next) => {
    await startBackgroundWait($, backgroundWait, e.isInteractive).catch(() => {});
    routingSync.turnActive = false;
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
    routingSync.sessionActive = true;
    savingsSessionActive = true;
    endedSessionId = null;
    resumePending = false;
    try {
      if (auto) {
        await $.command.register({ name: 'auto', description: 'Customize main agent model', immediate: true });
        if (auto.staticModel) await initStaticVariant($, auto);
        await customAutoRow($, auto, await mainModel($, auto));
        await syncAutoRouting($, options, auto, routingSync);
      }
      if (launchedEnabled) {
        const current = await readEnvironment($);
        await setRouting($, options, isRoutingEnabled(current), false);
      }
    } finally {
      // After the launch write, so a disabling result cannot be overwritten by it.
      await watchStartupValidation($, options, auto, routingSync);
    }
    await savingsSessionStart($, auto);
    return next(e);
  });

  on('session.end', {reason: ['clear', 'resume', 'logout', 'prompt_input_exit', 'other']}, async ($, e, next) => {
    await endBackgroundWait($, backgroundWait).catch(() => {});
    routingSync.sessionActive = false;
    routingSync.turnActive = false;
    routingSync.selectionGeneration++;
    routingSync.fallback = undefined;
    routingSync.fallbackCommand = undefined;
    if (sessionUsage) endedUsage.set(sessionUsage.sessionId, sessionUsage);
    // Native keeps the process on clear/resume without another session.start.
    savingsSessionActive = e.reason === 'clear' || e.reason === 'resume';
    resumePending = e.reason === 'resume';
    endedSessionId = str(e.sessionId) ?? sessionUsage?.sessionId ?? null;
    sessionEpoch += 1;
    sessionUsage = null;
    setEstimate($, null);
    // Clear/resume must not block the next prompt. Process exit waits for accepted
    // usage to reach disk, but never for an optional price calculation.
    const saved = flush($);
    if (!savingsSessionActive) await saved;
    if (pendingChooser || awaitingModelChoice || autoSave) await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
    resetChooser();
    internalModels.length = 0;
    pendingSelection?.cancel();
    return next(e);
  });

  on('prompt.submit', async ($, e, next) => {
    savingsIntroSubmitted ||= savingsVisible();
    startStatusBandTurn();
    await savingsPromptSubmit($, e, auto);
    return next(e);
  });

  // Claude permits one unmatched turn.step handler, so orchestration and savings share it.
  on('turn.step', async function* ($, e, forward) {
    if (auto && !e.agentId) routingSync.turnActive = true;
    if (auto && !e.agentId && !switchingAuto && !manualOffRequest) await syncAutoRouting($, options, auto, routingSync);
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
          const selected = await savingsMainModel($, auto);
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
        void publishSavingsStatusline($);
      }
      let completed = false;
      let forwarded = false;
      async function* modelStep() {
        forwarded = true;
        return yield* forward(request);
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
                accumulate(state, agent ?? 'main', base, served, beforeUserSwitch, routed, usage);
                state.dirty = true;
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
    // An Auto alias is a picker identity, not a gateway model. A subagent the router did
    // not route inherits the session's alias, so every loop sends the alias's real target.
    const model = routedModels.model(e.agentId)
      ?? (auto && !e.agentId && await autoSelected($, auto) ? await mainModel($, auto) : undefined)
      ?? (auto ? autoTarget(auto, e.model) : undefined);
    // The stream router takes the few calls it needs, as the validator follows `$` no further.
    const routing = {
      session: {id: () => $.session.id(), model: () => $.session.model()},
      // A server-side auto-mode verdict covers the call as the model wrote it.
      serverReview: async () => await $.env.get('CLAUDE_CODE_AUTO_MODE_SERVER') === '1',
      // Claude's local auto-mode fallback check is off when any of these is set, mirroring its
      // own CT(): any non-empty value for the first two, 1/true/yes/on for DO_NOT_TRACK.
      fallbackOff: async () => Boolean(await $.env.get('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'))
        || Boolean(await $.env.get('DISABLE_TELEMETRY'))
        || ['1', 'true', 'yes', 'on'].includes(`${await $.env.get('DO_NOT_TRACK') ?? ''}`.toLowerCase().trim()),
      routingEnabled: async () => isRoutingEnabled({
        ENABLE_SMART_ROUTING_V2: await $.env.get('ENABLE_SMART_ROUTING_V2'),
        ENABLE_SMART_ROUTING_SUBAGENT_ONLY: await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'),
      }),
      process: {run: (command: readonly string[], init: {stdin: string; timeoutMs: number}) => $.process.run(command, init)},
      clock: {now: () => $.clock.now(), every: (ms: number, tick: () => void) => $.clock.every(ms, tick)},
      ui: {invalidate: (name: 'ui.render') => $.ui.invalidate(name), log: (text: string) => $.ui.log(text)},
    };
    return yield* routeAgentStream(routing, e, trackedStep(model ? {...e, model} : e));
  });

  if (auto) {
    on('ui.render', {component:'Pane', requestId:AUTO_MODELS_PANE.id}, ($, e) => {
      const chooser = pendingChooser;
      const {Box, Text, Select} = $.ui.resolve(e);
      if (!chooser?.options || !chooser.choose) return Box({children:[]});
      const current = chooser.options[0];
      const heading = `${AUTO_MAIN_TITLE} (currently ${current.label}).`;
      // Native Select appends its value and caret after the label. Cover that line with the routing hint.
      return Box({flexDirection:'column', children:[
        Select({
          key:chooser.key, label:'\n', options:chooser.options,
          value:current.value, autoFocus:true, onSelect:chooser.choose,
        }),
        Box({position:'absolute', top:0, left:0, right:0, flexDirection:'column', children:[
          Text({wrap:'truncate-end', children:[heading]}),
          Text({wrap:'truncate-end', children:['Subagents will be smart routed.'.padEnd(e.props.bodyColumns)]}),
        ]}),
      ]});
    });
    on('ui.close', {id:AUTO_MODELS_PANE.id}, ($, e, next) => {
      if (e.origin.kind === 'person') {
        if (autoSave) return {value:undefined};
        pendingChooser = undefined;
      }
      return next(e);
    });
    on('ui.close', {id:'auto-main'}, ($, e, next) => {
      if (manualOffRequest?.phase === 'feedback' && !feedback.submitted) {
        manualOffRequest = undefined;
        if (routingSync.fallback !== undefined) scheduleAutoFallback($, auto, routingSync);
      }
      return next(e);
    });
    on('session.append', {door:'prompt'}, async ($, e, next) => {
      if (!e.agentId && !e.message.isMeta) {
        routingSync.turnActive = true;
        if (pendingChooser || awaitingModelChoice || autoSave) await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
        resetChooser();
      }
      return next(e);
    });
    on('classic.PreModelSwitch', {to_model:auto.models.flatMap(row => row.autoModel.endsWith('[1m]')
      ? [row.autoModel, row.autoModel.slice(0, -4)] : [row.autoModel])}, async ($, e, next) => {
      const result = await next(e);
      if (result.permissionDecision === 'deny' || result.permissionDecision === 'ask' || result.block || result.preventContinuation) return result;
      const to = resolveAutoModel(auto, e.to_model);
      if (routingSync.verdict === 'unsupported' && auto.models.some(row => row.autoModel === to)) {
        awaitingModelChoice = false;
        modelRequest = undefined;
        publicAutoEcho = undefined;
        showStatusBand();
        warnUnsupportedModelList();
        $.ui.invalidate('ui.render');
        return {...result, permissionDecision:'deny', reason:UNSUPPORTED_MODEL_LIST_WARNING};
      }
      if (resolveAutoModel(auto, e.requested_model) !== to || !auto.models.some(row => row.autoModel === to)) return result;
      const settings = await $.settings.read();
      const usage = await $.session.usage();
      const target = isStaticAuto(auto, to)
        ? auto.models.find(row => row.model === (modelRequest?.entry ?? auto.variant))?.autoModel ?? to
        : to;
      return sameAutoTarget(auto, e.from_model, target, settings.modelOverrides, usage.context?.window)
        ? {...result, permissionDecision:'allow'} : result;
    });
    on('command.run', { command: ['model', 'auto'] }, async ($, e, next) => {
      const save = async (selected: AutoPicker['models'][number], chooserRequest: object, baseline: string) => {
        if (autoSave) return;
        manualOffRequest = undefined;
        const active = auto.models.some(row => row.autoModel === baseline);
        const previousMain = isStaticAuto(auto, baseline) && modelRequest ? modelRequest.entry : await mainModel($, auto);
        if (pendingChooser !== chooserRequest || !routingSync.sessionActive) return;
        pendingChooser = undefined;
        pendingSelection?.cancel();
        const request: AutoSaveRequest = {
          model: selected.autoModel, baseline, phase:'running',
          finish: async () => {
            if (autoSave !== request || request.phase === 'saving') return;
            if (request.confirmation === 'cancelled') {
              await customAutoRow($, auto, await entryMainModel($, auto));
              if (autoSave === request) {
                clearAutoSave();
                await openChooser();
              }
              return;
            }
            request.phase = 'saving';
            try {
              if (await selectedModel($, auto) !== (active ? auto.staticModel ?? selected.autoModel : baseline)) {
                throw new Error('Claude did not accept the selected main model.');
              }
              if (autoSave !== request) return;
              await customAutoRow($, auto, selected.model);
              if (autoSave !== request) return;
              if (auto.staticModel) {
                auto.variant = selected.model;
                // A native confirmation still pending from the /model that opened
                // this chooser must not restore the main model it started from.
                modelRequest = undefined;
              }
              await $.store.set(auto.storeKey, selected.model);
              if (autoSave !== request) return;
              await syncAutoRouting($, options, auto, routingSync, 'picked');
              if (autoSave !== request) return;
              await recordSavingsModelSwitch($, auto);
              $.ui.invalidate('ui.render');
              await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => {
                $.ui.toast('Auto saved. Press Esc to close the main model chooser.');
              });
            } catch (error) {
              if (autoSave !== request) return;
              if (auto.staticModel) auto.variant = previousMain;
              if (await selectedModel($, auto) === baseline && autoSave === request) await customAutoRow($, auto, previousMain);
              if (autoSave !== request) return;
              await openChooser();
              $.ui.toast(`Could not save Auto: ${String(error)}. Check /model, then retry.`);
              $.ui.invalidate('ui.render');
            } finally {
              if (autoSave === request) {
                clearAutoSave();
              }
            }
          },
        };
        autoSave = request;
        switchingAuto = true;
        const run = async () => {
          if (autoSave !== request) return;
          try {
            if (active && auto.staticModel && selected.model !== previousMain) {
              const usage = await $.session.usage();
              if (autoSave !== request) return;
              if ((usage.context?.tokens ?? 0) > 0) {
                const answer = await $.ui.ask(
                  `Switch the main model to ${selected.label}? The new model will re-read the full conversation, which may use more tokens.`,
                  {header:'Switch model', options:['Yes, switch model', 'No, go back']},
                ).catch(() => undefined);
                if (autoSave !== request) return;
                if (answer !== 'Yes, switch model') {
                  request.confirmation = 'cancelled';
                  await request.finish();
                  return;
                }
              }
            }
            // The static row stays selected; only the main model it stands for changes.
            if (active && !auto.staticModel && selected.autoModel !== baseline) {
              // Native /model validates only the current custom option without discovery.
              await customAutoRow($, auto, selected.model);
              if (autoSave !== request) return;
              const result = await runInternalModel($, internalModels, selected.autoModel);
              if (autoSave !== request) return;
              // A panel result is not acceptance; native appends its confirmation later.
              const confirmation = result.text?.replace(/^<local-command-stdout>/, '');
              if (confirmation?.startsWith(AUTO_CONFIRMATION)) {
                request.confirmation ??= await selectedModel($, auto) === selected.autoModel ? 'accepted' : 'cancelled';
              } else if (confirmation?.startsWith('Set model to ')) request.confirmation = 'accepted';
              else if (confirmation && (confirmation.startsWith('Kept model as ') || MODEL_SWITCH_CANCELLED.test(confirmation) || MODEL_SWITCH_RETRY.test(confirmation))) request.confirmation = 'cancelled';
              else if (confirmation) throw new Error(confirmation);
              request.phase = 'waiting';
              if (!request.confirmation) return;
            }
            await request.finish();
          } catch (error) {
            if (autoSave !== request) return;
            if (await selectedModel($, auto) === baseline && autoSave === request) await customAutoRow($, auto, previousMain);
            if (autoSave !== request) return;
            clearAutoSave();
            await openChooser();
            $.ui.toast(`Could not save Auto: ${String(error)}. Check /model, then retry.`);
            $.ui.invalidate('ui.render');
          }
        };
        await run();
      };

      async function openChooser(): Promise<void> {
        if (pendingChooser || !routingSync.sessionActive || autoUnavailable()) return;
        // Native retains a Select's last submitted value by key, including a cancelled switch.
        const request: MainModelChooser = {key:`main-model-${++chooserGeneration}`};
        pendingChooser = request;
        async function recover(error: unknown): Promise<void> {
          if (pendingChooser !== request) return;
          pendingChooser = undefined;
          $.ui.toast(`Could not complete the Auto model selection: ${String(error)}. Try /model auto.`);
          await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
        }
        try {
          pendingSelection?.cancel();
          const baseline = await selectedModel($, auto);
          const current = isStaticAuto(auto, baseline) && modelRequest ? modelRequest.entry : await mainModel($, auto);
          const rows = [...auto.models.filter(row => row.model === current), ...auto.models.filter(row => row.model !== current)];
          if (pendingChooser !== request || !routingSync.sessionActive) return;
          request.options = rows.map(row => ({
            value:row.model, label:rows.some(other => other !== row && other.label === row.label)
              ? `${row.label} (${row.model})` : row.label,
          }));
          const choose = async (model: string) => {
            const selected = rows.find(row => row.model === model);
            if (!selected || pendingChooser !== request) return;
            const current = await selectedModel($, auto);
            if (pendingChooser !== request) return;
            if (current !== baseline) throw new Error('The model changed while the chooser was open');
            // Keep the seat behind native confirmations so cancellation can refocus it at any width.
            await save(selected, request, baseline);
          };
          request.choose = model => choose(model).catch(recover);
          const focusPane = async () => {
            if (pendingChooser !== request) return;
            const pane = await $.ui.open({...AUTO_MODELS_PANE, focus:true});
            if (pendingChooser !== request) {
              if (!pendingChooser) await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
              return;
            }
            if (!pane.isPlaced) throw new Error('Claude could not place the chooser pane');
          };
          await focusPane();
          // Native dismisses /model after this callback and then accepts keyboard focus.
          if (pendingChooser === request) pendingSelection = $.clock.after(0, () => focusPane().catch(recover));
        } catch (error) {
          await recover(error);
        }
      }
      reopenChooser = openChooser;
      if (e.command === 'auto') {
        if (manualOffRequest?.phase === 'committing') return {};
        if (manualOffRequest) {
          resetChooser();
          await $.ui.close({id:'auto-main'}).catch(() => undefined);
          if (routingSync.fallback !== undefined) scheduleAutoFallback($, auto, routingSync);
        }
        if (pendingChooser) return {};
        clearAutoSave();
        await openChooser();
        return {};
      }
      const internalCommand = internalModels.includes(e.args)
        && (switchingAuto || (e.origin?.kind === 'plugin' && e.origin.name === 'ug-smart-router'));
      let entry: string | undefined;
      if (!internalCommand) {
        const retry = routingSync.verdict === 'failed';
        if (pendingChooser || awaitingModelChoice || autoSave) await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
        resetChooser();
        awaitingModelChoice = true;
        entry = await entryMainModel($, auto);
        modelRequest = { entry, retry, baseline: await selectedModel($, auto) };
        await customAutoRow($, auto, entry);
      }
      let command = e;
      publicAutoEcho = undefined;
      if (e.args.trim().toLowerCase() === 'auto') {
        const model = entry ?? await entryMainModel($, auto);
        command = { ...e, args: auto.staticModel ?? auto.models.find((row) => row.model === model)!.autoModel };
        publicAutoEcho = { model: command.args, args: e.args, origin: e.origin };
      }
      let result;
      try {
        result = await next(command);
      } catch (error) {
        publicAutoEcho = undefined;
        throw error;
      }
      if (internalCommand) return result;
      const canRetryValidation = Boolean((options.validateCommand as string[] | undefined)?.length);
      if (!e.args.trim() && typeof result.ref === 'number'
        && (!autoUnavailable() || (routingSync.verdict === 'failed' && canRetryValidation))) {
        try {
          // Narrow terminals only seat panes opened by the person's command.
          await $.ui.open(AUTO_MODELS_PANE);
          if (autoUnavailable() && (routingSync.verdict !== 'failed' || !canRetryValidation)) {
            await $.ui.close({id:AUTO_MODELS_PANE.id});
            dismissAutoChooser();
            return result;
          }
          if (offFeedbackRequired(await $.env.get('ISAAC_SMART_ROUTER_FEEDBACK'), await $.env.get('SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING'))) {
            await $.ui.open({id:'auto-main', title:'Smart Router feedback'});
            await $.ui.close({id:'auto-main'});
          }
        } catch (error) {
          await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
          await $.ui.close({id:'auto-main'}).catch(() => undefined);
          $.ui.toast(`Could not prepare Auto controls: ${String(error)}. Retry /model or restart ug claude.`);
          return result;
        }
      }
      if (e.args.trim().toLowerCase() === 'auto' && awaitingModelChoice && !autoUnavailable() && await autoSelected($, auto)) {
        awaitingModelChoice = false;
        await openChooser();
      }
      return result;
    });
    on('command.describe', { command: ['auto', 'smart-router', 'smart-router-orchestrator'] }, ($, e, next) =>
      next({ ...e, isHidden: true }));
    on('skill.prompt', { skill: ['smart-router', 'smart-router-orchestrator'] }, () =>
      ({ text: 'Routing is controlled only by the user selecting Auto in /model. Do not change routing controls through a skill.' }));
    // The native confirmation also fires when Auto was already selected. A model
    // change hook alone misses that first-use/reselection case. Defer the next
    // chooser focus until the model picker has closed; never self-dispatch /auto.
    on('session.append', { door: 'command' }, async ($, e, next) => {
      const content = e.message?.content;
      const text = Array.isArray(content) ? content.filter((b) => b.type === 'text').map((b) => b.text).join('\n') : '';
      const keptModel = text.startsWith(MODEL_KEPT_PREFIX);
      const setModel = text.startsWith(MODEL_SET_PREFIX);
      const stdout = text.replace(/^<local-command-stdout>/, '');
      const retryModel = MODEL_SWITCH_RETRY.test(stdout);
      const cancelledModel = MODEL_SWITCH_CANCELLED.test(stdout);
      const switchAborted = cancelledModel || retryModel;
      const keptOrAborted = keptModel || switchAborted;
      const selected = setModel || keptOrAborted ? await selectedModel($, auto) : undefined;
      const saving = autoSave && !e.agentId
        && ((e.origin.kind === 'plugin' && e.origin.name === 'ug-smart-router') || (keptOrAborted && e.origin.kind === 'engine'))
        && ((setModel && selected === autoSave.model) || switchAborted || (keptModel && selected === autoSave.baseline))
        ? autoSave : undefined;
      if (saving) {
        saving.confirmation = keptOrAborted ? 'cancelled' : 'accepted';
        const index = internalModels.indexOf(saving.model);
        if (index >= 0) internalModels.splice(index, 1);
      }
      const fallbackSwitch = setModel && e.origin.kind === 'engine' && routingSync.sessionActive
        && routingSync.fallbackCommand?.model === selected
        && routingSync.fallbackCommand.generation === routingSync.selectionGeneration;
      const internalIndex = selected && (fallbackSwitch || (e.origin.kind === 'plugin' && e.origin.name === 'ug-smart-router'))
        ? internalModels.indexOf(selected) : -1;
      const internalSwitch = Boolean(saving) || internalIndex >= 0 || fallbackSwitch;
      if (!internalSwitch && (setModel || keptModel)) {
        pendingManualOff?.cancel();
        pendingManualOff = undefined;
        routingSync.selectionGeneration++;
        routingSync.fallback = undefined;
      }
      if (internalIndex >= 0) internalModels.splice(internalIndex, 1);
      const retryAuto = modelRequest?.retry === true;
      if (setModel || keptModel || cancelledModel) {
        // A public selection of the static Auto row enters it with the main model
        // the /model command started from; switches never change the native row.
        if (!internalSwitch && (setModel || keptModel) && selected && isStaticAuto(auto, selected) && modelRequest) auto.variant = modelRequest.entry;
        modelRequest = undefined;
      }
      const previousAuto = routingSync.model;
      const manualModel = setModel && !internalSwitch ? await selectedModel($, auto) : undefined;
      const requested: ManualOffRequest | undefined = manualModel && previousAuto && auto.models.some(row => row.autoModel === previousAuto)
        && !auto.models.some(row => row.autoModel === manualModel)
        && offFeedbackRequired(await $.env.get('ISAAC_SMART_ROUTER_FEEDBACK'), await $.env.get('SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING'))
        && isRoutingEnabled(await readSessionEnvironment($))
        ? {autoModel: previousAuto, manualModel, phase:'restoring'} : undefined;
      const restored = internalSwitch && manualOffRequest?.phase === 'restoring'
        && selected === manualOffRequest.autoModel ? manualOffRequest : undefined;
      const request = requested ?? restored;
      if (!internalSwitch && setModel) manualOffRequest = requested;
      // Close any chooser before forwarding the native confirmation.
      // Forwarding first can dismiss /model and expose the pane for one frame.
      const dismiss = !internalSwitch && (keptModel || cancelledModel || (setModel && !await autoSelected($, auto)));
      if (dismiss) {
        pendingChooser = undefined;
        awaitingModelChoice = false;
        pendingSelection?.cancel();
        await $.ui.close({id:AUTO_MODELS_PANE.id}).catch(() => undefined);
        await $.ui.close({id:'auto-main'}).catch(() => undefined);
        if (setModel && !request) await syncAutoRouting($, options, auto, routingSync);
        // Reselecting Auto keeps the model; it still retries a failed check.
        else if (keptModel && await autoSelected($, auto)) await syncAutoRouting($, options, auto, routingSync, 'picked');
        else if (keptModel) {
          showStatusBand();
          $.ui.invalidate('ui.render');
        }
      }
      const echo = MODEL_COMMAND_ECHO.exec(text);
      const echoModel = echo ? resolveAutoModel(auto, echo[2]) : undefined;
      // Claude 2.1.290 stamps typed native model-command echoes as unclassified.
      const pendingEcho = echo && publicAutoEcho?.model === echoModel
        && (sameOrigin(publicAutoEcho.origin, e.origin)
          || (publicAutoEcho.origin.kind !== 'plugin' && e.origin.kind === 'unclassified'))
        ? publicAutoEcho : undefined;
      const echoArgs = pendingEcho?.args ?? 'Auto';
      const autoEcho = echo && (pendingEcho
        || (e.origin.kind === 'plugin' && e.origin.name === 'ug-smart-router')
        || (!e.agentId && e.origin.kind === 'engine' && autoSave?.model === echoModel))
        && auto.models.some((row) => row.autoModel === echoModel);
      if (pendingEcho) publicAutoEcho = undefined;
      const staticConfirmation = Boolean(selected && isStaticAuto(auto, selected));
      const autoConfirmation = !(setModel || keptModel) ? undefined
        : staticConfirmation && auto.variant ? auto.models.find(row => row.model === auto.variant)
        : auto.models.find(row => row.autoModel === selected);
      const confirmation = autoEcho || autoConfirmation ? {
        ...e, message: { ...e.message, content: content.map((block) => block.type === 'text' ? {
          ...block, text: autoEcho ? block.text.replace(MODEL_COMMAND_ECHO, (_match, before, _model, after) => before + echoArgs + after)
            : autoConfirmation ? formatAutoConfirmation(block.text) : block.text,
        } : block) },
      } : e;
      const result = await next(confirmation);
      if (saving) {
        if (saving.phase === 'waiting') $.clock.after(0, saving.finish);
        return result;
      }
      if (request) {
        if (restored) request.phase = 'feedback';
        pendingManualOff = $.clock.after(0, async () => {
          if (manualOffRequest !== request) return;
          if (!restored) {
            switchingAuto = true;
            try {
              await runInternalModel($, internalModels, request.autoModel);
              if (await selectedModel($, auto) !== request.autoModel) throw new Error('Claude did not restore Auto.');
            } catch (error) {
              manualOffRequest = undefined;
              $.ui.toast(`Could not restore Auto: ${String(error)}. Check /model before continuing.`);
              return;
            } finally {
              switchingAuto = false;
            }
            return;
          }
          try {
            if (autoUnavailable()) await syncAutoRouting($, options, auto, routingSync, 'validated');
            if (manualOffRequest !== request || await selectedModel($, auto) !== request.autoModel) return;
            // Native command.run skips this plugin's own hooks. Bind the existing form directly.
            feedback.routingOffPending = () => manualOffRequest === request;
            feedback.readRoutingEnabled = async () => isRoutingEnabled(await readEnvironment($));
            feedback.cancelRoutingOff = () => {
              if (manualOffRequest !== request) return;
              manualOffRequest = undefined;
              if (routingSync.fallback !== undefined) scheduleAutoFallback($, auto, routingSync);
            };
            feedback.disableRouting = async (sessionControlArgs) => {
              if (manualOffRequest !== request || await selectedModel($, auto) !== request.autoModel) {
                throw new Error('The model selection changed. Select a model again.');
              }
              request.phase = 'committing';
              switchingAuto = true;
              let disabled = false;
              try {
                await setRouting($, options, false, 'manual', sessionControlArgs);
                disabled = true;
                if (manualOffRequest !== request) throw new Error('The model selection changed while updating routing.');
                await runInternalModel($, internalModels, request.manualModel);
                if (manualOffRequest !== request) throw new Error('The model selection changed while selecting the manual model.');
                if (await selectedModel($, auto) !== request.manualModel) throw new Error('Claude did not accept the manual model.');
                if (manualOffRequest !== request) throw new Error('The model selection changed.');
                routingSync.model = request.manualModel;
                routingSync.failedModel = undefined;
                routingSync.fallback = undefined;
                manualOffRequest = undefined;
              } catch (error) {
                if (manualOffRequest !== request) {
                  if (routingSync.sessionActive && auto) await syncAutoRouting($, options, auto, routingSync);
                  throw error;
                }
                try {
                  await runInternalModel($, internalModels, request.autoModel);
                  if (await selectedModel($, auto) !== request.autoModel) throw new Error('Claude did not restore Auto.');
                } catch (restoreError) {
                  $.ui.toast(`Could not restore Auto: ${String(restoreError)}. Check /model before continuing.`);
                }
                if (disabled && manualOffRequest === request && !autoUnavailable()) {
                  try {
                    await setRouting($, options, true, 'manual');
                  } catch (restoreError) {
                    $.ui.toast(`Could not reenable Smart Routing: ${String(restoreError)}. Restart ug claude to retry.`);
                  }
                }
                $.ui.toast(`Could not select the manual model: ${String(error)}.`);
                throw error;
              } finally {
                switchingAuto = false;
                if (manualOffRequest === request) manualOffRequest = undefined;
                if (routingSync.fallback !== undefined) scheduleAutoFallback($, auto, routingSync);
              }
              showStatusBand();
              $.ui.invalidate('ui.render');
            };
            feedback.paneId = 'auto-main';
            if (!feedback.openRoutingOff) throw new Error('Feedback controls are unavailable.');
            const error = await feedback.openRoutingOff();
            if (error) {
              feedback.paneId = undefined;
              if (manualOffRequest === request) manualOffRequest = undefined;
              $.ui.toast(error);
            }
          } catch (error) {
            if (manualOffRequest === request) manualOffRequest = undefined;
            feedback.paneId = undefined;
            $.ui.toast(`Could not open the feedback form: ${String(error)}. Retry selecting a model in /model.`);
          }
          if (!manualOffRequest && routingSync.fallback !== undefined) scheduleAutoFallback($, auto, routingSync);
          $.ui.invalidate('ui.render');
        });
        return result;
      }
      if (dismiss && setModel) {
        showStatusBand();
        $.ui.invalidate('ui.render');
      }
      if (internalSwitch || dismiss) return result;
      if (setModel && await autoSelected($, auto)) {
        const showChooser = awaitingModelChoice;
        awaitingModelChoice = false;
        await syncAutoRouting($, options, auto, routingSync, retryAuto ? 'picked' : undefined);
        $.ui.invalidate('ui.render');
        if (showChooser && await autoSelected($, auto)) await reopenChooser?.();
      }
      return result;
    });
  }

  on('tool.describe', {tool: ['Agent', 'Task']}, async ($, e, next) => {
    if (auto && !await autoSelected($, auto)) return next(e);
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

  // The installed smart-router skill already supplies the slash command.
  registerRoutingLogs(on, options, launchedEnabled, Boolean(auto && (options.validateCommand as string[] | undefined)?.length));
  // Omnigent matches the "smart-router" command name exactly; update Omnigent if it changes.
  on('command.run', {command: 'smart-router'}, async ($, e, next) => {
    const command = parseSmartRouterCommand(e.args);
    if (auto) return { text: 'Choose Auto in /model to enable Smart Routing, or choose a model to turn it off. Use /model auto to customize the main agent model.' };
    if (!command) return {text: 'Usage: /smart-router on|off|logs'};
    if (!launchedEnabled) return {text: 'Smart Router was not enabled for this session.'};
    if (command.action === 'off') {
      feedback.readRoutingEnabled = async () => isRoutingEnabled(await readEnvironment($));
      feedback.disableRouting = async (sessionControlArgs) => {
        await setRouting($, options, false, 'manual', sessionControlArgs);
        showStatusBand();
        $.ui.invalidate('ui.render');
      };
    }
    return next(e);
  });
  registerIsaacFeedback(on, feedback, options.isaacExecutable as string, options.isaacFeedbackDirectory as string);
  // External integrations match the "smart-router" command name exactly.
  on('command.run', {command: 'smart-router'}, async ($, e) => {
    const action = parseSmartRouterCommand(e.args)?.action;
    const validateCommand = options.validateCommand as string[] | undefined;
    let enabled = action === 'on';
    try {
      const verdict = enabled && validateCommand?.length ? await validateToggle($, validateCommand) : undefined;
      enabled &&= !verdict?.disabled;
      await setRouting($, options, enabled, 'manual');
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
  registerStatusBand(on, auto, savingsVisible);
  registerSubagentRouting(on, options, auto?.models.map(row => row.autoModel));
  // Claude allows one unmatched turn.complete handler per plugin, so both modules share it.
  on('turn.complete', async ($, e, next) => {
    await completeBackgroundWait($, backgroundWait, e.agentId, e.isAborted).catch(() => {});
    if (auto && !e.agentId) routingSync.turnActive = false;
    endSubagentRoutingTurn(e.isAborted);
    if (endStatusBandTurn()) $.ui.invalidate('ui.render');
    const result = await next(e);
    if (auto && !e.agentId && modelRequest && !manualOffRequest && !autoSave && !switchingAuto) {
      const request = modelRequest;
      $.clock.after(0, async () => {
        if (!routingSync.sessionActive || routingSync.turnActive || modelRequest !== request
          || manualOffRequest || autoSave || switchingAuto) return;
        const selected = await selectedModel($, auto);
        if (modelRequest !== request) return;
        if (selected !== request.baseline && auto.models.some(row => row.autoModel === selected)) {
          if (isStaticAuto(auto, selected)) auto.variant = request.entry;
          modelRequest = undefined;
          await syncAutoRouting($, options, auto, routingSync, request.retry ? 'picked' : undefined);
        }
        if (routingSync.fallback !== undefined) scheduleAutoFallback($, auto, routingSync);
      });
    } else if (auto && !e.agentId && routingSync.fallback !== undefined) scheduleAutoFallback($, auto, routingSync);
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
const TOKEN_KEYS = [
  'input_tokens',
  'output_tokens',
  'cache_creation_input_tokens',
  'cache_read_input_tokens',
] as const;
const CACHE_SPLIT_KEYS = ['ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'] as const;

type Totals = Record<(typeof TOKEN_KEYS)[number], number> & {
  cache_creation?: Partial<Record<(typeof CACHE_SPLIT_KEYS)[number], number>>;
};
type Entry = {
  agent: string;
  baseline: string;
  served: string;
  before_user_switch: boolean;
  routed?: boolean;
  usage: Totals;
};
// The pricer's segment: a saving, or a cost increase when routing chose pricier models.
type Estimate = { saved: boolean; amount: string; percent: string; expiresAt: number; revision: number };

const num = (value: unknown): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : 0;

const str = (value: unknown): string | null => (typeof value === 'string' && value ? value : null);

// Set from the launch's plugin options by register.
const SAVINGS_READER_TTL_MS = 5000;
let savingsPublicationTtlMs = 0;
let pricer: string[] = [];
let usageDirectory: string | null = null;
let savingsStatuslineReceipt: string | null = null;
let savingsActivation: string | null = null;
let savingsIntroSubmitted = false;
let savingsCompact = false;
let statuslinePublishing: Promise<void> | undefined;
let statuslineRequested = false;
let statuslineAvailable = false;
let savingsConfigured = false;
let version: string | null = null;
let savingsSessionActive = true;
let savingsActive = false;
let savingsControlRevision = 0;
let savingsRefresh: { cancel: () => void } | undefined;

function stopSavingsRefresh(): void {
  savingsRefresh?.cancel();
  savingsRefresh = undefined;
  savingsCompact = false;
}

type SessionUsage = {
  sessionId: string;
  usagePath: string;
  entries: Map<string, Entry>;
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
let sessionEpoch = 0;
let endedSessionId: string | null = null;
let resumePending = false;
let estimate: Estimate | null = null;
let flushing: Promise<void> | undefined;
let rerun = false;
let pricing: Promise<void> | undefined;
let priceRequested: SessionUsage | null = null;

async function savingsMainModel($: EngineInterface, auto?: AutoPicker): Promise<string | null> {
  try {
    const selected = str(await $.session.model());
    return selected && auto ? autoTarget(auto, selected) ?? selected : selected;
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
): void {
  const key = JSON.stringify([agent, baseline, served, beforeUserSwitch, routed]);
  let entry = state.entries.get(key);
  if (!entry) {
    entry = {
      agent,
      baseline,
      served,
      before_user_switch: beforeUserSwitch,
      routed,
      usage: {
        input_tokens: 0,
        output_tokens: 0,
        cache_creation_input_tokens: 0,
        cache_read_input_tokens: 0,
      },
    };
    state.entries.set(key, entry);
  }
  for (const k of TOKEN_KEYS) entry.usage[k] += num(usage[k]);
  // The 5m/1h cache-write split is only summed where the API reported it.
  const split = usage.cache_creation;
  // Split-only responses still need a total in the persisted cumulative record.
  if (usage.cache_creation_input_tokens === undefined) {
    entry.usage.cache_creation_input_tokens += CACHE_SPLIT_KEYS.reduce((sum, key) => sum + num(split?.[key]), 0);
  }
  if (split && typeof split === 'object') {
    const sums = entry.usage.cache_creation ?? {};
    for (const k of CACHE_SPLIT_KEYS) if (k in split) sums[k] = (sums[k] ?? 0) + num(split[k]);
    entry.usage.cache_creation = sums;
  }
}

function validTokenUsage(usage: any): boolean {
  const optionalTokens = (value: unknown): boolean => value === undefined
    || (typeof value === 'number' && Number.isInteger(value) && value >= 0);
  if (!usage || typeof usage !== 'object' || Array.isArray(usage)
    || !TOKEN_KEYS.every(key => optionalTokens(usage[key]))) return false;
  const split = usage.cache_creation;
  const hasCounts = TOKEN_KEYS.some(key => usage[key] !== undefined);
  if (split === undefined) return hasCounts;
  return split !== null && typeof split === 'object'
    && !Array.isArray(split) && CACHE_SPLIT_KEYS.every(key => optionalTokens(split[key]))
    && (hasCounts || CACHE_SPLIT_KEYS.some(key => split[key] !== undefined))
    && (usage.cache_creation_input_tokens === undefined
      || CACHE_SPLIT_KEYS.reduce((sum, key) => sum + num(split[key]), 0) <= usage.cache_creation_input_tokens);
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
  return saved.entries.every((item: any) => {
    const usage = item?.usage;
    if (!str(item?.agent) || !str(item?.baseline) || !str(item?.served) || !validTokenUsage(usage)) return false;
    return !['routed', 'before_user_switch'].some(key => item[key] !== undefined && typeof item[key] !== 'boolean');
  });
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
    savingsCompact = false;
    if (active) {
      savingsIntroSubmitted = false;
      savingsActivation = crypto.randomUUID();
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
      savingsIntroSubmitted = savingsCompact = false;
      savingsActivation = crypto.randomUUID();
      endedSessionId = null;
      if (sessionUsage) endedUsage.set(sessionUsage.sessionId, sessionUsage);
      const previous = endedUsage.get(sessionId);
      if (previous) {
        // Reuse the owner while saves or requests are pending. An unfinished load
        // gets a fresh object so its old callback cannot populate the resumed state.
        sessionUsage = previous.canPersist ? previous
          : { ...previous, entries: new Map(), routedAgents: new Set(), seeding: undefined };
        sessionUsage.dirty = true;
      } else {
        sessionUsage = {
          sessionId, usagePath: `${usageDirectory}/${encodeURIComponent(sessionId)}.json`,
          entries: new Map(), routedAgents: new Set(), startModel: null, firstPromptSeen: false,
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

async function savingsPromptSubmit($: EngineInterface, e: any, auto?: AutoPicker): Promise<void> {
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
    const selected = await savingsMainModel($, auto);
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

function estimateOf(output: any, startedAt: number | undefined, revision: number): Estimate | null {
  const value = output?.savings;
  const validForMs = num(output?.valid_for_ms);
  if (startedAt === undefined || validForMs <= 0) return null;
  if (!value || typeof value !== 'object' || typeof value.saved !== 'boolean') return null;
  const amount = str(value.amount);
  const percent = str(value.percent);
  const expiresAt = startedAt + validForMs;
  return amount && percent && Number.isFinite(expiresAt)
    ? { saved: value.saved, amount, percent, expiresAt, revision } : null;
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

// Native status-line commands inherit this process's environment. A short lease
// suppresses stale values after a denied update, hot reload, or interrupted hook.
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
            saved: estimate.saved, amount: estimate.amount, compact: savingsIntroSubmitted,
            // Keep the reader alive without showing old totals beside a current cost.
            pending: state.dirty || state.pendingSteps > 0 || estimate.revision !== state.writeRevision,
            expires_at: Math.min(estimate.expiresAt, now + savingsPublicationTtlMs),
          }) : undefined;
        const result = await $.env.set('UCODE_CLAUDE_SAVINGS', value);
        if (result?.deny) throw new Error('Savings status-line publication denied');
        statuslineAvailable = value !== undefined;
      } catch {
        statuslineAvailable = false;
        if (savingsCompact) {
          savingsCompact = false;
          $.ui.invalidate('ui.render');
        }
      }
    }
  })().finally(() => {
    statuslinePublishing = undefined;
    if (statuslineRequested) void publishSavingsStatusline($);
  });
  return statuslinePublishing;
}

function setEstimate($: EngineInterface, next: Estimate | null): void {
  if (next === null) stopSavingsRefresh();
  if (JSON.stringify(next) !== JSON.stringify(estimate)) {
    estimate = next;
    // Claude Code only redraws the band when its props change, not when module state does.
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
        if (!state.dirty && state.pendingSteps === 0 && endedUsage.get(state.sessionId) === state) endedUsage.delete(state.sessionId);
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

// Styled like the status band: a bold label, the amount in a pill, a dim italic trailer.
// Nothing until there is an estimate: the band and prompt hint already show routing state.
function savingsRow({ Box, Text }: any): unknown {
  if (!estimate) return null;
  const color = estimate.saved ? 'green' : 'yellow';
  const children: unknown[] = [
    Text({
      bold: true,
      children: [estimate.saved ? '💰 Est. saved with smart routing' : 'Smart routing cost'],
    }),
    Text({ bold: true, color: 'black', backgroundColor: color, children: [` ${estimate.amount} `] }),
    Text({ color, children: [`${estimate.saved ? '' : 'more '}(${estimate.percent})`] }),
  ];
  if (version) {
    children.push(
      Text({ dimColor: true, italic: true, children: [`— Unity Gateway Smart Router v${version}`] }),
    );
  }
  return Box({ flexDirection: 'row', columnGap: 1, children });
}

async function recordSavingsModelSwitch($: EngineInterface, auto?: AutoPicker): Promise<void> {
  try {
    await ready($);
    const state = sessionUsage;
    if (!state?.canPersist || state.firstMainModel === null || !savingsSessionActive) return;
    const selected = await savingsMainModel($, auto);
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

function savingsVisible(): boolean {
  return savingsDisplayable() && !savingsCompact && !statusBandTakesPriority();
}

async function refreshSavingsCompact($: EngineInterface): Promise<void> {
  const state = sessionUsage;
  const activation = savingsActivation;
  let compact = false;
  if (savingsDisplayable() && statuslineAvailable && savingsIntroSubmitted && savingsStatuslineReceipt && state && activation) {
    try {
      const receipt = JSON.parse(await $.fs.read(savingsStatuslineReceipt));
      const now = await savingsNow($);
      // Allow the reader's two-second refresh plus scheduling slack, but never
      // reuse an acknowledgement from an earlier activation of this session.
      compact = savingsDisplayable() && statuslineAvailable && receipt?.session_id === state.sessionId
        && receipt?.activation === activation && typeof receipt?.rendered_at === 'number'
        && Number.isFinite(receipt.rendered_at) && now !== undefined
        && receipt.rendered_at <= now && now - receipt.rendered_at < SAVINGS_READER_TTL_MS;
    } catch {}
  }
  if (state !== sessionUsage || activation !== savingsActivation) return;
  if (compact !== savingsCompact) {
    savingsCompact = compact;
    $.ui.invalidate('ui.render');
  }
}

function registerSavings(on: On, options: PluginOptions, auto?: AutoPicker): void {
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
  version = str(raw.orchestrator_version);

  // Native confirmations retain switches away and back between model requests.
  on('session.append', { door: 'command' }, async ($, e, next) => {
    const content = e.message?.content;
    const setModel = Array.isArray(content) && content.some(block =>
      block.type === 'text' && block.text.startsWith(MODEL_SET_PREFIX));
    const result = await next(e);
    if (!e.agentId && setModel) await recordSavingsModelSwitch($, auto);
    return result;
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
    // Only an existing estimate needs refreshes for expiry and file-based off/on toggles.
    if (!savingsSessionActive || estimate === null) {
      stopSavingsRefresh();
    } else if (!savingsRefresh) {
      try {
        savingsRefresh = $.clock.every(1000, async () => {
          await expireEstimate($);
          if (!savingsSessionActive || estimate === null) {
            stopSavingsRefresh();
            return;
          }
          try {
            await refreshSavingsState($);
            void publishSavingsStatusline($);
            await refreshSavingsCompact($);
          } catch {}
        });
      } catch {}
    }
    const theirs = await next(e);
    if (!savingsVisible()) return theirs;
    const ui = $.ui.resolve(e);
    const row = savingsRow(ui);
    if (row === null) return theirs;
    return theirs ? ui.Box({ flexDirection: 'column', children: [theirs, row] }) : row;
  });
}

async function savingsSessionStart($: EngineInterface, auto?: AutoPicker): Promise<void> {
  if (await ready($)) {
    const state = sessionUsage;
    const selected = await savingsMainModel($, auto);
    if (state && state === sessionUsage && savingsSessionActive) {
      if (state.startModel === null && selected !== null) {
        state.startModel = selected;
        state.dirty = true;
      }
      void flush($);
    }
  }
}
