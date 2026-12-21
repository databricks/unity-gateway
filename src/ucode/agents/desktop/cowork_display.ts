import type { On } from 'claude-code';

type Decision = { model: string; display_model?: string; rationale: string; title: string };
const clean = (value: string, limit: number): string => value
  .replace(/\u001b\[[0-?]*[ -/]*[@-~]/g, '')
  .replace(/[\u0000-\u001f\u007f-\u009f]/g, ' ').replace(/\s+/g, ' ').trim().slice(0, limit);
const displayModel = (decision: Decision): string =>
  typeof decision.display_model === 'string' && decision.display_model.trim() ? decision.display_model : decision.model;
const label = (decision: Decision): string =>
  `Smart Router · Selected: ${clean(displayModel(decision), 240)} · Task: ${decision.title} · Reason: ${clean(decision.rationale, 1200) || 'No reason returned by router.'}`;
const headerLabel = (original: string, decision: Decision): string => {
  const model = clean(displayModel(decision).replace(/^system\.ai\./, ''), 80);
  return `${clean(original || 'Subagent task', 80)} · ${model}`;
};

type RoutingState = {
  enabled?: boolean;
  decisions: Map<string, Decision>; attempted: Set<string>;
  guards: Map<string, string>; origins: Map<string, {route_origin: string; display_guard: string}>;
};

// The savings snapshot the shared pricer accepts (ucode.smart_routing.savings).
const TOKEN_KEYS = ['input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'] as const;
const CACHE_SPLIT_KEYS = ['ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'] as const;
const USAGE_HISTORY_LIMIT = 200;
type UsageTotals = Record<(typeof TOKEN_KEYS)[number], number> & {
  cache_creation?: Partial<Record<(typeof CACHE_SPLIT_KEYS)[number], number>>;
};
type UsageEntry = {agent: string; baseline: string; served: string; routed?: boolean; usage: UsageTotals};
type UsageState = {
  sessionId: string | null;
  entries: Map<string, UsageEntry>;
  requests: {entry: UsageEntry; at?: number}[];
  routedAgents: Set<string>;
  routedBaselines: Map<string, string>;
  mainModel: string | null;
  incomplete: boolean;
  historyComplete: boolean;
  pending: number;
  ready: Promise<void> | null;
  writes: Promise<void>;
  loadFailed: boolean;
};
const num = (value: unknown): number => (typeof value === 'number' && Number.isFinite(value) ? value : 0);

function freshUsage(): UsageState {
  return {
    sessionId: null, entries: new Map(), requests: [], routedAgents: new Set(), routedBaselines: new Map(),
    mainModel: null, incomplete: false, historyComplete: true, pending: 0,
    ready: null, writes: Promise.resolve(), loadFailed: false,
  };
}

function validTokenUsage(usage: any): boolean {
  const optionalTokens = (value: unknown): boolean => value === undefined
    || (typeof value === 'number' && Number.isInteger(value) && value >= 0);
  if (!usage || typeof usage !== 'object' || Array.isArray(usage)
    || !TOKEN_KEYS.every(key => optionalTokens(usage[key]))) return false;
  const split = usage.cache_creation;
  const hasCounts = TOKEN_KEYS.some(key => usage[key] !== undefined);
  if (split === undefined) return hasCounts;
  return split !== null && typeof split === 'object' && !Array.isArray(split)
    && CACHE_SPLIT_KEYS.every(key => optionalTokens(split[key]))
    && (hasCounts || CACHE_SPLIT_KEYS.some(key => split[key] !== undefined))
    && (usage.cache_creation_input_tokens === undefined
      || CACHE_SPLIT_KEYS.reduce((sum, key) => sum + num(split[key]), 0) <= usage.cache_creation_input_tokens);
}

const validUsageEntry = (entry: any): entry is UsageEntry =>
  typeof entry?.agent === 'string' && entry.agent
  && typeof entry?.baseline === 'string' && entry.baseline
  && typeof entry?.served === 'string' && entry.served
  && (entry?.routed === undefined || typeof entry.routed === 'boolean')
  && validTokenUsage(entry?.usage);

function accumulateUsage(
  state: UsageState, agent: string, baseline: string, served: string,
  routed: boolean | undefined, raw: any, at: number | undefined,
): void {
  const counts = Object.fromEntries(TOKEN_KEYS.map(key => [key, num(raw[key])])) as UsageTotals;
  const split = raw.cache_creation;
  if (raw.cache_creation_input_tokens === undefined) {
    counts.cache_creation_input_tokens = CACHE_SPLIT_KEYS.reduce((sum, key) => sum + num(split?.[key]), 0);
  }
  if (split && typeof split === 'object') {
    counts.cache_creation = {};
    for (const key of CACHE_SPLIT_KEYS) if (key in split) counts.cache_creation[key] = num(split[key]);
  }
  const key = JSON.stringify([agent, baseline, served, routed]);
  let entry = state.entries.get(key);
  if (!entry) {
    entry = {agent, baseline, served, routed, usage: {
      input_tokens: 0, output_tokens: 0, cache_creation_input_tokens: 0, cache_read_input_tokens: 0,
    }};
    state.entries.set(key, entry);
  }
  for (const token of TOKEN_KEYS) entry.usage[token] = num(entry.usage[token]) + counts[token];
  if (counts.cache_creation) {
    const sums = entry.usage.cache_creation ?? {};
    for (const token of CACHE_SPLIT_KEYS) {
      if (token in counts.cache_creation) sums[token] = num(sums[token]) + num(counts.cache_creation[token]);
    }
    entry.usage.cache_creation = sums;
  }
  state.requests.push({entry: {agent, baseline, served, routed, usage: counts}, at});
  if (state.requests.length > USAGE_HISTORY_LIMIT) {
    state.requests.splice(0, state.requests.length - USAGE_HISTORY_LIMIT);
    state.historyComplete = false;
  }
}

async function recordUsage(state: UsageState, $: any, event: Record<string, any>, result: any): Promise<boolean> {
  await ensureUsage($, state);
  const raw = result?.usage;
  if (!validTokenUsage(raw)) return false;
  const agentId = typeof event.agentId === 'string' && event.agentId ? event.agentId : null;
  const served = (typeof event.model === 'string' && event.model)
    || (typeof raw.model === 'string' && raw.model) || null;
  // Only a routed child claims a saving against the main model; other work prices at its own rate.
  const routed = agentId !== null && state.routedAgents.has(agentId);
  const baseline = agentId === null || !routed ? served : state.routedBaselines.get(agentId);
  if (!served || !baseline) return false;
  let at: number | undefined;
  try {
    const now = await $.clock.now();
    if (typeof now === 'number' && Number.isFinite(now)) at = now / 1000;
  } catch {}
  accumulateUsage(state, agentId ?? 'main', baseline, served, agentId === null ? undefined : routed, raw, at);
  return true;
}

function usageSnapshot(sessionId: string, state: UsageState): Record<string, unknown> {
  return {
    version: 2,
    session_id: sessionId,
    main_model: state.mainModel,
    routed_agents: [...state.routedAgents],
    routed_baselines: Object.fromEntries(state.routedBaselines),
    entries: [...state.entries.values()],
    requests: state.requests,
    request_history_complete: state.historyComplete,
    incomplete_usage: state.incomplete,
    pending_steps: state.pending,
  };
}

function normalizeEntry(entry: UsageEntry): UsageEntry {
  const usage = {...entry.usage};
  if (usage.cache_creation_input_tokens === undefined) {
    usage.cache_creation_input_tokens = CACHE_SPLIT_KEYS.reduce((sum, key) => sum + num(usage.cache_creation?.[key]), 0);
  }
  for (const key of TOKEN_KEYS) usage[key] = num(usage[key]);
  return {...entry, usage};
}

function restoreUsage(saved: any, state: UsageState): void {
  if (!saved || saved.version !== 2 || !Array.isArray(saved.entries)
    || !saved.entries.every(validUsageEntry)
    || (saved.requests !== undefined && (!Array.isArray(saved.requests)
      || !saved.requests.every((request: any) => validUsageEntry(request?.entry)
        && (request.at === undefined || (typeof request.at === 'number' && Number.isFinite(request.at))))))
    || (saved.pending_steps !== undefined && (!Number.isInteger(saved.pending_steps) || saved.pending_steps < 0))) {
    throw new Error('Invalid saved usage');
  }
  state.entries = new Map(saved.entries.map((entry: UsageEntry) => {
    const normalized = normalizeEntry(entry);
    return [JSON.stringify([entry.agent, entry.baseline, entry.served, entry.routed]), normalized];
  }));
  if (state.entries.size !== saved.entries.length) throw new Error('Duplicate saved usage');
  const requests: {entry: UsageEntry; at?: number}[] = (saved.requests ?? []).map((request: any) => ({
    entry: normalizeEntry(request.entry), at: request.at,
  }));
  if (requests.length > USAGE_HISTORY_LIMIT) requests.splice(0, requests.length - USAGE_HISTORY_LIMIT);
  state.requests = requests;
  for (const agent of Array.isArray(saved.routed_agents) ? saved.routed_agents : []) {
    if (typeof agent === 'string' && agent) state.routedAgents.add(agent);
  }
  if (saved.routed_baselines && typeof saved.routed_baselines === 'object') {
    for (const [agent, model] of Object.entries(saved.routed_baselines)) {
      if (typeof model === 'string' && model && !state.routedBaselines.has(agent)) state.routedBaselines.set(agent, model);
    }
  }
  state.mainModel ??= typeof saved.main_model === 'string' && saved.main_model ? saved.main_model : null;
  state.incomplete ||= saved.incomplete_usage === true || saved.pending_steps > 0;
  state.historyComplete = saved.request_history_complete !== false
    && (saved.requests ?? []).length <= USAGE_HISTORY_LIMIT;
}
// The route and usage commands both read the Cowork routing config the plugin was written with.
async function configuredCommand($: any, key: 'routeCommand' | 'usageCommand'): Promise<string[]> {
  const config = JSON.parse(await $.fs.read(`${$.plugin.root}/hooks/cowork-display.json`));
  return [...config[key], '--config', `${$.plugin.root}/cowork-routing.json`];
}
async function hook($: any, payload: Record<string, any>, timeoutMs = 60000) {
  return $.process.run(await configuredCommand($, 'routeCommand'), {
    stdin: JSON.stringify({...payload, session_id: await $.session.id()}), timeoutMs,
  });
}
async function logs($: any, decision?: string) {
  const config = JSON.parse(await $.fs.read(`${$.plugin.root}/hooks/cowork-display.json`));
  const result = await $.process.run([...config.logsCommand, '--session', await $.session.id(), '--format', 'markdown',
    ...(decision ? ['--decision', decision] : [])], {timeoutMs: 10000});
  const text = result.stdout.trimEnd();
  if (result.isStdoutTruncated || (result.exitCode !== 0 && !text)) throw new Error('Logs unavailable');
  return {text};
}

async function runUsageCommand($: any, flags: string[], sessionId: string, stdin?: string) {
  return $.process.run([...await configuredCommand($, 'usageCommand'), '--session', sessionId, ...flags],
    {stdin, timeoutMs: 45000});
}

function ensureUsage($: any, state: UsageState): Promise<void> {
  return state.ready ??= startUsage($, state);
}

async function startUsage($: any, state: UsageState): Promise<void> {
  try {
    state.sessionId = await $.session.id();
    const result = await runUsageCommand($, ['--load'], state.sessionId);
    if (result.exitCode !== 0 || result.isStdoutTruncated) throw new Error('Usage load failed');
    if (result.stdout.trim()) restoreUsage(JSON.parse(result.stdout), state);
  } catch { state.loadFailed = true; }
}

async function usageReport($: any, state: UsageState) {
  const report = state.writes.then(async () => {
    await ensureUsage($, state);
    if (state.loadFailed) throw new Error('Usage unavailable');
    state.sessionId ??= await $.session.id();
    const result = await runUsageCommand($, [], state.sessionId, JSON.stringify(usageSnapshot(state.sessionId, state)));
    const text = result.stdout.trimEnd();
    if (result.isStdoutTruncated || result.exitCode !== 0 || !text) throw new Error('Usage unavailable');
    return {text};
  });
  state.writes = report.then(() => {}, () => {});
  return report;
}

function flushUsage($: any, state: UsageState): void {
  state.writes = state.writes.then(async () => {
    await ensureUsage($, state);
    if (state.loadFailed || !state.sessionId) return;
    // A restart restores the last durable snapshot, so an unsaved turn would be undercounted silently.
    try {
      const result = await runUsageCommand($, ['--save'], state.sessionId, JSON.stringify(usageSnapshot(state.sessionId, state)));
      if (result.exitCode !== 0) state.incomplete = true;
    } catch { state.incomplete = true; }
  }).catch(() => {});
}
async function controls($: any, state: RoutingState, applied: Set<string>, action = 'status') {
  const result = await hook($, {hook_event_name: 'NativeControl', action});
  const response = result.exitCode === 0 ? JSON.parse(result.stdout) : undefined;
  if (typeof response?.enabled !== 'boolean') throw new Error('Controls unavailable');
  state.enabled = response.enabled;
  if (typeof response.controls_path === 'string') {
    await $.env.set('UCODE_SESSION_ENV_FILE', response.controls_path);
    await $.env.set('ENABLE_SMART_ROUTING_SUBAGENT_ONLY', response.enabled ? '1' : '0');
    await $.env.set('SMART_ROUTER_NAME', response.router_name);
  }
  if (!response.enabled) for (const id of state.decisions.keys()) if (!applied.has(id)) state.decisions.delete(id);
  return response;
}
async function route($: any, state: RoutingState, tool: string, id: string, input: Record<string, any>, agentId?: string, origin = 'tool-call') {
  const {decisions, attempted} = state;
  if (attempted.has(id)) return decisions.get(id);
  if (input.resume || input.subagent_type === 'fork') return;
  attempted.add(id);
  state.origins.set(id, {route_origin: origin, display_guard: state.guards.get(agentId ?? '') ?? 'stream-not-observed'});
  try {
    const result = await hook($, {
      hook_event_name: 'NativeRoute', agent_id: agentId, tool_name: tool,
      tool_use_id: id, tool_input: input, display: {phase: 'selected', ...state.origins.get(id)},
    });
    if (state.enabled === false) return;
    const decision = result.exitCode === 0 ? JSON.parse(result.stdout) : undefined;
    if (typeof decision?.model !== 'string' || !decision.model || typeof decision.rationale !== 'string') return;
    const record: Decision = {...decision, title: clean(typeof input.prompt === 'string' ? input.prompt : 'Subagent task', 80)};
    decisions.set(id, record);
    return record;
  } catch { return; }
}

async function* displayStep(
  $: any, event: Record<string, any>, next: any, state: RoutingState,
  applied: Set<string>, rewritten: Set<string>, headers: Map<string, string>,
) {
  const {guards, decisions} = state;
  if (!event.agentId) {
    try { await controls($, state, applied); } catch {}
  }
  // A changed call needs native local permission review, as in the CLI stream integration.
  let guard = 'guard-read-failed';
  try {
    const serverReview = await $.env.get('CLAUDE_CODE_AUTO_MODE_SERVER') === '1';
    const fallbackOff = Boolean(await $.env.get('CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC'))
      || Boolean(await $.env.get('DISABLE_TELEMETRY'))
      || ['1', 'true', 'yes', 'on'].includes(`${await $.env.get('DO_NOT_TRACK') ?? ''}`.toLowerCase().trim());
    guard = serverReview ? 'server-review' : fallbackOff ? 'local-fallback-disabled' : 'rewrite-allowed';
  } catch {}
  guards.set(event.agentId ?? '', guard);
  // Desktop draws only the call's own description, so under server review that field alone changes;
  // Desktop 7.37095.0 / agent 2.1.331 runs the relabelled call.
  if (guard !== 'rewrite-allowed' && guard !== 'server-review') return yield* next(event);
  const header = guard === 'server-review';
  const source = next(event);
  const held: any[] = [];
  const calls = new Map<number, {tool: string; id: string; json: string}>();
  const release = async function* () {
    const inputs = new Map<number, Record<string, any>>();
    await Promise.all([...calls].map(async ([index, call]) => {
      try {
        const input = JSON.parse(call.json);
        if (!input || typeof input !== 'object' || Array.isArray(input)) return;
        inputs.set(index, input);
        await route($, state, call.tool, call.id, input, event.agentId, 'stream');
      } catch { /* Invalid arguments remain native validation's responsibility. */ }
    }));
    const written = new Set<number>();
    for (const chunk of held) {
      const call = chunk.kind === 'input' ? calls.get(chunk.index) : undefined;
      const decision = call && decisions.get(call.id);
      const input = inputs.get(chunk.index);
      if (!call || !decision || !input) { yield chunk; continue; }
      if (written.has(chunk.index)) continue;
      written.add(chunk.index);
      rewritten.add(call.id);
      const description = header ? headerLabel(input.description, decision) : label(decision);
      if (header) headers.set(call.id, description);
      yield {...chunk, json: JSON.stringify({...input, description})};
    }
    held.length = 0;
    calls.clear();
  };
  try {
    while (true) {
      const item = await source.next();
      if (item.done) {
        yield* release();
        return item.value;
      }
      const chunk = item.value;
      if (chunk.kind === 'tool' && (chunk.name === 'Agent' || chunk.name === 'Task')) {
        calls.set(chunk.index, {tool: chunk.name, id: chunk.id, json: ''});
      }
      if (!calls.size) { yield chunk; continue; }
      if (chunk.kind === 'input' && calls.has(chunk.index)) calls.get(chunk.index)!.json += chunk.json;
      held.push(chunk);
      if (chunk.kind === 'stop') yield* release();
    }
  } finally { await source.return?.(undefined); }
}

export function register(on: On): void {
  const decisions = new Map<string, Decision>();
  const attempted = new Set<string>();
  const applied = new Set<string>();
  const guards = new Map<string, string>();
  const origins = new Map<string, {route_origin: string; display_guard: string}>();
  const rewritten = new Set<string>();
  const callLabels = new Set<string>();
  const headers = new Map<string, string>();
  const launches = new Map<string, {model?: string; agentId?: string; deny?: string}>();
  const state = {decisions, attempted, guards, origins};
  let usage = freshUsage();

  on('session.start', async ($, event, next) => {
    try {
      await $.command.register({name: 'smart-router', description: 'Control Smart Router or inspect this task’s routing log', immediate: true});
    } catch {}
    try { await controls($, state, applied); } catch {}
    usage = freshUsage();
    usage.ready = startUsage($, usage);
    return next(event);
  });

  on('command.run', {command: ['smart-router', 'ug:smart-router']}, async ($, event) => {
    const action = event.args.trim();
    if (action === 'usage') {
      try { return await usageReport($, usage); }
      catch { return {text: 'Could not read this task’s usage estimate. '
        + (usage.loadFailed ? 'Start a new task to try again.' : 'Retry the command.')}; }
    }
    const query = action.match(/^logs(?:\s+--id\s+([0-9a-f]{4,32}))?$/);
    if (query) {
      try { return await logs($, query[1]); }
      catch { return {text: 'Could not read this task’s routing log. Retry the command.'}; }
    }
    if (action !== 'on' && action !== 'off') return {text: 'Usage: /smart-router on|off|usage|logs [--id <ID>]'};
    try { return {text: (await controls($, state, applied, action)).text}; }
    catch { return {text: 'Could not update Smart Router. Retry the command.'}; }
  });

  on('turn.step', async function* ($, event, next) {
    // session.start may replace `usage` mid-step; settle against the state we started in.
    const current = usage;
    void ensureUsage($, current);
    if (!event.agentId && typeof event.model === 'string' && event.model) current.mainModel = event.model;
    current.pending += 1;
    let finished = false;
    let result: any;
    try {
      result = yield* displayStep($, event, next, state, applied, rewritten, headers);
      finished = true;
    } finally {
      if (!finished) {
        current.pending -= 1;
        current.incomplete = true;
        if (event.agentId) flushUsage($, current);
      }
    }
    // Recording waits for the restore without holding the step result back.
    current.writes = current.writes.then(async () => {
      let recorded = false;
      try { recorded = await recordUsage(current, $, event, result); } catch {}
      current.pending -= 1;
      if (!recorded) current.incomplete = true;
    });
    // Background children can finish after the parent's last flush.
    if (event.agentId) flushUsage($, current);
    return result;
  });

  on('tool.call', {tool: ['Agent', 'Task']}, async ($, event, next) => {
    const {tool, tool_use_id, agentId, ...input} = event;
    if (tool_use_id) {
      if (typeof input.description === 'string' && (input.description.startsWith('Smart Router · Selected: ')
        || input.description === headers.get(tool_use_id))) callLabels.add(tool_use_id);
      await route($, state, tool, tool_use_id, input, agentId);
    }
    const result = await next(event);
    const decision = decisions.get(tool_use_id);
    if (!decision) return result;
    const launch = launches.get(tool_use_id);
    const display = {phase: 'tool-completed', ...origins.get(tool_use_id), stream_label_produced: rewritten.has(tool_use_id),
      native_call_has_label: callLabels.has(tool_use_id),
      spawn_observed: Boolean(launch),
      native_launch_reported: Boolean(launch?.agentId && !launch.deny),
      tool_denied: Boolean(result.deny), tool_error: Boolean(result.isError)};
    try {
      await hook($, {hook_event_name: 'NativeDisplay', tool_use_id, display}, 3000);
    } catch {}
    if (result.deny !== undefined || result.isError || !launch?.agentId || launch.deny
      || callLabels.has(tool_use_id)) return result;
    // An unlabelled call has no visible decision in Desktop; as in the CLI, the receipt lets the parent report it.
    const identity = JSON.stringify({
      agent_id: launch.agentId, selected_model: decision.model,
      launched_model: launch.model ?? null, router_reason: clean(decision.rationale, 1200),
    });
    return {...result, context: [...(result.context ?? []),
      `Smart Router launch: ${identity}. When you report this child's work to the user, name its launched_model `
      + 'and briefly give the router_reason, e.g. "(routed to <model>: <reason>)". Use launched_model, not the requested model.',
    ]};
  });

  on('agent.spawn', async ($, event, next) => {
    const decision = !event.resume && !event.fork && decisions.get(event.tool_use_id);
    const baseline = usage.mainModel;
    const result = await next(decision ? {...event, model: decision.model} : event);
    if (decision) {
      applied.add(event.tool_use_id);
      launches.set(event.tool_use_id, result);
      // Their later responses price against the main model even after routing turns off.
      if (typeof result?.agentId === 'string' && result.agentId && !result.deny) {
        usage.routedAgents.add(result.agentId);
        if (baseline) usage.routedBaselines.set(result.agentId, baseline);
      }
    }
    return result;
  });

  on('turn.complete', ($, event, next) => {
    if (event.isAborted) {
      for (const id of decisions.keys()) if (!applied.has(id)) decisions.delete(id);
    }
    // Durable after each parent turn, so a restarted task restores its accounting.
    if (!event.agentId) flushUsage($, usage);
    return next(event);
  });
}
