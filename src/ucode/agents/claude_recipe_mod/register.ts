import type { EngineInterface, On } from 'claude-code';
import {
  DEFAULT_MODEL_FIELD, DEFAULT_RECIPE, DISABLED_RECIPE, RECIPE_FIELD,
} from './constants.ts';
import { mergeExtraBody } from './extra-body.ts';
import { isRoutingEnabled, readControls } from './routing-state.ts';
import { boundedRouteRead, GATE_PROTECTED_WAIT_MS, PendingCaptures, PROTECTED_CONFLICT, RequestGate, RouteSettingsCache, type GateLease } from './request_gate.ts';
import { captureMatcher, classifyRoute, isFamilyAlias, providerFromHeaders, supportsDispatch } from './route_classifier.ts';
import { RecipeOwnership } from './recipe_ownership.ts';

// Writes the launch's smart-router recipe into `CLAUDE_CODE_EXTRA_BODY`, which Claude's security
// default reserves to policy-tier mods and denies to the user-tier session mod. ug installs it
// beside ug-headers as an organization mod in the managed append tier, after model rewrites.
// A `/smart-router` toggle lands in the environment during its command, and this mod re-reads
// the flags on every turn step, so the next request carries it whatever the order of the mods.
// Only the recipe and `default_model` are managed; capture-capable clients omit known legacy recipes unless isolation degrades.
// A session that carries only the default-model marker never routed, so a caller's recipe
// field stays; a route that cannot be read in time uses the unclassified body.
// The mod also tags Claude's entrypoint for published configurations.

// Preserve Claude's entrypoint for gateway interaction-mode parsing.
export function withEntrypoint(headers: string | undefined, interactive: boolean | undefined, runningVersion?: string): string | undefined {
  if (headers === undefined || typeof interactive !== 'boolean') return undefined;
  const lines = headers.split(/\r?\n/);
  const index = lines.findIndex((line) => /^user-agent\s*:/i.test(line));
  if (index < 0) return undefined;
  const value = lines[index].slice(lines[index].indexOf(':') + 1).trim();
  const configuredVersion = /^ucode\/\S+ claude\/(unknown|\d[A-Za-z0-9._+-]*)(?=\s|$)/.exec(value)?.[1];
  if (!configuredVersion) return undefined;
  const owned = /(?:^|\s)claude-code\/\S+ \(external, (?:cli|sdk-cli)\)(?=\s|$)/.exec(value);
  const remaining = owned ? value.slice(0, owned.index) + value.slice(owned.index + owned[0].length) : value;
  if (/(?:^|\s)claude-(?:cli|code)\//i.test(remaining)) return undefined;
  const validVersion = /^\d[A-Za-z0-9._+-]*$/;
  const version = [runningVersion, configuredVersion].find((v) => v !== undefined && validVersion.test(v));
  if (!version) return undefined;
  const token = `claude-code/${version} (external, ${interactive ? 'cli' : 'sdk-cli'})`;
  const insertAt = /\s+\([^()]*;[^()]*\)$/.exec(value)?.index ?? value.length;
  const tagged = owned
    ? `${value.slice(0, owned.index)} ${token}${value.slice(owned.index + owned[0].length)}`
    : `${value.slice(0, insertAt)} ${token}${value.slice(insertAt)}`;
  if (tagged === value) return undefined;
  lines[index] = `User-Agent: ${tagged}`;
  return lines.join(headers.includes('\r\n') ? '\r\n' : '\n');
}

// Published configurations run this policy mod without the per-launch header mod.
// Only fill attribution fields in an existing managed gateway header.
function withLaunchTags(headers: string, extras: string | undefined): string {
  if (!extras) return headers;
  try {
    const launch = JSON.parse(extras);
    if (typeof launch?.isaac_launch_id !== 'string' || !launch.isaac_launch_id.trim()) return headers;
    return headers.replace(/^(Databricks-Ai-Gateway-Request-Tags:[ \t]*)([^\r\n]*)/im, (line, prefix, value) => {
      const tags = JSON.parse(value);
      if (!tags || typeof tags !== 'object' || Array.isArray(tags) ||
          Object.values(tags).some(v => typeof v !== 'string')) return line;
      let changed = false;
      for (const key of ['isaac_launch_id', 'isaac_session_template', 'omnigent_origin', 'omnigent_scheduled_task_id']) {
        if (!(key in tags) && typeof launch[key] === 'string') {
          tags[key] = launch[key];
          changed = true;
        }
      }
      if (tags.source === 'isaac-cli' && launch.source === 'isaac-omni') {
        tags.source = launch.source;
        changed = true;
      }
      return changed ? prefix + JSON.stringify(tags) : line;
    });
  } catch {
    return headers;
  }
}

async function applyAttribution($: EngineInterface, interactive: boolean | undefined, version: string | undefined): Promise<void> {
  try {
    const headers = await $.env.get('ANTHROPIC_CUSTOM_HEADERS');
    if (!headers) return;
    const base = withEntrypoint(headers, interactive, version) ?? headers;
    const extras = await $.env.get('ISAAC_REQUEST_TAG_EXTRAS').catch(() => undefined);
    const tagged = withLaunchTags(base, extras);
    if (tagged !== headers) await $.env.set('ANTHROPIC_CUSTOM_HEADERS', tagged);
  } catch {
    // Attribution is best-effort; never block the recipe or the turn.
  }
}

const DEGRADATION_NOTICE = 'Smart Router recipe isolation fell back to unclassified behavior after contention.';


async function routingFlags($: EngineInterface): Promise<Record<string, unknown> | null> {
  // Claude's capability scanner requires literal environment-variable names.
  const environment: Record<string, unknown> = {
    ENABLE_SMART_ROUTING_V2: await $.env.get('ENABLE_SMART_ROUTING_V2'),
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'),
  };
  // No routing flags in the environment: not a ug-routed launch, so the body is not ours.
  if (!Object.values(environment).some((value) => typeof value === 'string')) return null;
  const sessionFile = await $.env.get('UCODE_SESSION_ENV_FILE');
  if (sessionFile) {
    try {
      const controls = await readControls({
        launchFile: sessionFile,
        directory: await $.env.get('UCODE_SESSION_CONTROLS_DIR'),
        sessionId: () => $.session.id(),
        read: (path: string) => $.fs.read(path),
        exists: (path: string) => $.fs.exists(path),
      });
      for (const key of Object.keys(environment)) {
        if (typeof controls?.[key] === 'string') environment[key] = controls[key];
      }
      if (sessionFile.endsWith('.cowork.json')) {
        environment.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = controls?.ENABLE_SMART_ROUTING_SUBAGENT_ONLY === '1' ? '1' : '0';
      }
    } catch {
      if (sessionFile.endsWith('.cowork.json')) {
        environment.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0';
      }
      // Match the routing hooks' inherited-environment fallback for unreadable controls.
    }
  }
  if (sessionFile?.endsWith('.cowork.json')) environment.ENABLE_SMART_ROUTING_V2 = '0';
  return environment;
}

async function isCowork($: EngineInterface): Promise<boolean> {
  return (await $.env.get('UCODE_SESSION_ENV_FILE'))?.endsWith('.cowork.json') === true;
}

async function childStateKey($: EngineInterface, agentId: string): Promise<string> {
  return `cowork:${await $.session.id()}:${agentId}`;
}

function warnUnisolated($: EngineInterface, warning: {sent: boolean}): void { if (warning.sent) return; warning.sent = true; try { $.ui.log("recipe could not be isolated for this step; attribution may be the caller's"); $.ui.log(DEGRADATION_NOTICE); } catch {
  // Logging must not interrupt delivery.
} }

type WriterOptions = {
  legacy?: boolean; model?: string; enterRoute?: (body: string, model?: string, unchanged?: boolean) => Promise<GateLease | undefined>;
  warning?: {sent: boolean}; attempt?: number; ownership?: RecipeOwnership;
};

async function apply(
  $: EngineInterface,
  flags?: Record<string, unknown> | null,
  recordDisabledRecipe = false,
  options: WriterOptions = {},
): Promise<string | null | undefined> {
  if (flags === undefined) flags = await routingFlags($);
  const rawDefaultModel = await $.env.get('UG_CLAUDE_DEFAULT_MODEL');
  const defaultModel = typeof rawDefaultModel === 'string' ? rawDefaultModel.trim() : '';
  // A ug launch carries routing flags or its default-model marker; neither means the
  // session is not ug's, and its body is left alone. The marker is inherited by a plain
  // claude subprocess of a ug session, which counts as part of that session.
  if (flags === null && !defaultModel) return;
  const current = await $.env.get('CLAUDE_CODE_EXTRA_BODY');
  let body: Record<string, unknown>;
  try {
    const parsed: unknown = current ? JSON.parse(current) : {};
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return;
    body = parsed as Record<string, unknown>;
  } catch {
    return; // A caller body that is not a JSON object is left alone.
  }
  // The recipe: a routed session carries one, a disabled session only rewrites one already
  // there, and a body ug never routed gains none. `flags !== null` is checked directly so
  // strict TypeScript narrows `flags` past its reassignment above.
  let recipe: string | undefined;
  if (flags !== null && isRoutingEnabled(flags)) {
    const configured = await $.env.get('SMART_ROUTER_NAME');
    recipe = typeof configured === 'string' && configured.trim() ? configured : DEFAULT_RECIPE;
  } else if (flags !== null && recordDisabledRecipe) {
    // Explicit task controls record off even when a settings reload dropped the recipe field;
    // a session carrying only the marker never routed, so nothing is recorded for it.
    recipe = DISABLED_RECIPE;
  } else if (flags !== null && RECIPE_FIELD in body) {
    recipe = DISABLED_RECIPE;
  }
  // An empty marker sets nothing, so a caller's `default_model` stays.
  const fields: Record<string, unknown> = {};
  if (options.legacy !== true && recipe !== undefined && body[RECIPE_FIELD] !== recipe) fields[RECIPE_FIELD] = recipe;
  if (defaultModel && body[DEFAULT_MODEL_FIELD] !== defaultModel) fields[DEFAULT_MODEL_FIELD] = defaultModel;
  const ownedRecipe = !!options.ownership?.owns(current) && RECIPE_FIELD in body;
  const removeRecipe = options.legacy === true && ownedRecipe;
  if (removeRecipe) options.ownership!.restore(current, body);
  const merged = Object.keys(fields).length || removeRecipe
    ? mergeExtraBody(removeRecipe ? JSON.stringify(body) : current, fields) : current;
  const release = await options.enterRoute?.(JSON.stringify([merged]), options.model, merged === current);
  if (options.enterRoute && !release) return;
  const latest = release ? await $.env.get('CLAUDE_CODE_EXTRA_BODY') : current;
  if (latest !== current) {
    release?.release();
    if ((options.attempt ?? 0) < 3) return apply($, flags, recordDisabledRecipe, {...options, attempt: (options.attempt ?? 0) + 1});
    try { const parsed = latest ? JSON.parse(latest) : {}; if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return; } catch { return; }
    if (options.warning) warnUnisolated($, options.warning); return latest ?? null;
  }
  if (release?.degraded && options.legacy !== undefined) { // Fall back to main's unclassified body.
    const result = await apply($, flags, recordDisabledRecipe, {ownership: options.ownership});
    release.ready(); if (release.notice) try { $.ui.log(DEGRADATION_NOTICE); } catch {
      // Logging must not interrupt delivery.
    }
    return result;
  }
  if (merged !== current) {
    const write = () => $.env.set('CLAUDE_CODE_EXTRA_BODY', merged!);
    if (options.ownership) await options.ownership.write(merged!, !removeRecipe && (RECIPE_FIELD in fields || ownedRecipe), write, current, body);
    else await write();
  }
  release?.ready();
  if (release?.notice) try { $.ui.log(DEGRADATION_NOTICE); } catch {
    // Logging must not interrupt delivery.
  }
  return merged ?? null;
}

async function applyForRoute($: EngineInterface, {
  flags, recordDisabledRecipe = false, model, enterRoute, legacyWire = false, readSettings, warning, ownership,
}: {
  flags?: Record<string, unknown> | null; recordDisabledRecipe?: boolean; model?: string;
  enterRoute?: WriterOptions['enterRoute']; legacyWire?: boolean; warning?: {sent: boolean};
  readSettings?: () => Promise<Readonly<Record<string, unknown>> | undefined>; ownership?: WriterOptions['ownership'];
} = {}): Promise<string | null | undefined> {
  if (flags === undefined) flags = await routingFlags($);
  const alias = isFamilyAlias(model);
  let selected = model, settings: Readonly<Record<string, unknown>> | undefined, provider: string | undefined, aliasTarget: string | undefined, unreadable = false;
  if (!legacyWire && flags !== null) {
    provider = providerFromHeaders(await $.env.get('ANTHROPIC_CUSTOM_HEADERS').catch(() => undefined));
    if (!provider) {
      [selected, settings] = await Promise.all([
        model === undefined ? boundedRouteRead((ms, fire) => $.clock.after(ms, fire), () => $.session.model()) : Promise.resolve(model),
        alias ? Promise.resolve({}) : readSettings ? readSettings() : boundedRouteRead((ms, fire) => $.clock.after(ms, fire), () => $.settings.read()),
      ]);
      if (settings && typeof settings === 'object' && !Array.isArray(settings) && isFamilyAlias(selected)) {
        const family = selected.replace(/\[1m\]$/, '');
        const familyDefaults: Record<string, () => Promise<string | undefined>> = {
          opus: () => $.env.get('ANTHROPIC_DEFAULT_OPUS_MODEL'), sonnet: () => $.env.get('ANTHROPIC_DEFAULT_SONNET_MODEL'),
          haiku: () => $.env.get('ANTHROPIC_DEFAULT_HAIKU_MODEL'), fable: () => $.env.get('ANTHROPIC_DEFAULT_FABLE_MODEL')};
        try { aliasTarget = await familyDefaults[family](); } catch { unreadable = true; }
      }
    }
  }
  const {legacy, targetModel} = classifyRoute({flags, model, selected, settings, provider, aliasTarget, unreadable, legacyWire});
  return apply($, flags, recordDisabledRecipe, {legacy, model: targetModel, enterRoute: !legacyWire && (flags !== null || alias) ? enterRoute : undefined, warning, ownership});
}

export function register(on: On): void {
  const mainTurns = new Map<string, Record<string, unknown>>();
  const children = new Map<string, Record<string, unknown>>();
  let currentMainTurn: string | undefined;
  let coworkInitialized = false;
  let interactive: boolean | undefined;
  let runningVersion: string | undefined;
  const warning = {sent: false};
  const ownership = new RecipeOwnership();
  const gate = new RequestGate();
  const turnSettings = new RouteSettingsCache();
  const pending = new PendingCaptures<{model: string; body: Record<string, unknown>}>();
  on('http.fetch', async ($, e, next) => {
    if (supportsDispatch(runningVersion) && next.origin.plugin === 'engine' &&
        e.init?.method?.toUpperCase() === 'POST' && e.url.split('?', 1)[0]?.endsWith('/v1/messages')) {
      const headers = e.init.headers as unknown as {get?: (name: string) => string | null} | Record<string, string> | [string, string][];
      const get = (name: string) => typeof (headers as {get?: unknown})?.get === 'function'
        ? (headers as {get: (name: string) => string | null}).get(name)
        : (Array.isArray(headers) ? headers : Object.entries(headers ?? {})).find(([key]) => key.toLowerCase() === name)?.[1];
      const agent = get('x-claude-code-agent-id'), kind = get('x-claude-code-request-class');
      if (!agent || !pending.has(agent) || (kind && kind !== 'subagent') || typeof e.init.body !== 'string') return next(e);
      const matches = captureMatcher(e.init.body);
      if (matches) pending.releaseMatching(agent, matches);
    }
    return next(e);
  });
  on('env.set', {name: 'SMART_ROUTER_NAME'}, async ($, e, next) => {
    const result = await next(e);
    // Cowork can load its module after session.start and after the policy's first turn.step.
    if (!coworkInitialized && await isCowork($)) {
      const flags = await routingFlags($);
      if (flags) {
        if (currentMainTurn) mainTurns.set(currentMainTurn, flags);
        let release = () => {};
        const enterRoute = async (body: string, _model?: string, unchanged?: boolean) => {
          const acquired = await gate.enter(body, {after: (ms, fire) => $.clock.after(ms, fire), wait: false, unchanged});
          if (acquired) release = acquired.release;
          return acquired;
        };
        try {
          const legacyWire = !supportsDispatch(runningVersion);
          coworkInitialized = (await applyForRoute($, {flags, recordDisabledRecipe: true, enterRoute: legacyWire ? undefined : enterRoute, legacyWire, warning, ownership})) !== undefined;
        } finally {
          release();
        }
      }
    }
    return result;
  });
  on('agent.spawn', async ($, e, next) => {
    if (!await isCowork($)) return next(e);
    const flags = await routingFlags($);
    const result = await next(e);
    if (flags && result.agentId && !result.deny && !e.resume) {
      children.set(result.agentId, flags);
      await $.store.set(await childStateKey($, result.agentId), flags).catch(() => undefined);
    }
    return result;
  });

  on('session.start', async ($, e, next) => {
    warning.sent = false; turnSettings.clear(); ownership.clear();
    interactive = typeof e.isInteractive === 'boolean' ? e.isInteractive : undefined;
    try {
      runningVersion = (await $.session.version()).version;
    } catch {
      runningVersion = undefined;
    }
    await applyAttribution($, interactive, runningVersion);
    await applyForRoute($, {legacyWire: !supportsDispatch(runningVersion), ownership});
    return next(e);
  });
  // Claude rebuilds its client per request and a settings reload resets the variable, so add the
  // recipe again before each one.
  on('turn.step', async function* ($, e, next) {
    const legacyWire = !supportsDispatch(runningVersion), deadline = new AbortController();
    const deadlineTimer = legacyWire ? undefined : $.clock.after(Math.max(0, Math.min(GATE_PROTECTED_WAIT_MS, (next.budget?.remainingMs ?? Infinity) - 1000)), () => deadline.abort());
    const readSettings = () => turnSettings.read(e.turnId, () => boundedRouteRead((ms, fire) => $.clock.after(ms, fire), () => $.settings.read()));
    let release = () => {};
    let expectedBody: string | null | undefined, targetModel = e.model;
    const enterRoute = async (body: string, model?: string, unchanged?: boolean) => {
      if (model) targetModel = model;
      const acquired = await gate.enter(body, {after: (ms, fire) => $.clock.after(ms, fire), signal: next.signal, unchanged, deadline: deadline.signal});
      if (acquired) release = acquired.release;
      return acquired;
    };
    try {
      await applyAttribution($, interactive, runningVersion);
      const options = {model: e.model, enterRoute: legacyWire ? undefined : enterRoute, legacyWire, readSettings, warning, ownership};
      if (!e.agentId) currentMainTurn = e.turnId;
      if (await isCowork($)) {
        coworkInitialized = true;
        const states = e.agentId ? children : mainTurns;
        const key = e.agentId ?? e.turnId;
        let flags = states.get(key);
        if (!flags && e.agentId) {
          const saved = await $.store.get(await childStateKey($, e.agentId)).catch(() => undefined);
          if (saved && typeof saved === 'object' && !Array.isArray(saved)) flags = saved as Record<string, unknown>;
        }
        if (!flags) {
          flags = await routingFlags($) ?? undefined;
          if (flags && e.agentId) await $.store.set(await childStateKey($, e.agentId), flags).catch(() => undefined);
        }
        if (flags) states.set(key, flags);
        if (!e.agentId && states.size > 128) states.delete(states.keys().next().value!);
        expectedBody = await applyForRoute($, {...options, flags: flags ?? null, recordDisabledRecipe: true});
      } else {
        expectedBody = await applyForRoute($, options);
      }
      if (e.agentId && supportsDispatch(runningVersion) && expectedBody !== undefined) {
        const agent = e.agentId;
        release = pending.hold(agent, {model: targetModel.replace(/\[1m\]$/, ''), body: JSON.parse(expectedBody || '{}')}, release);
      }
      const stream = next(e);
      // The request is built before the first chunk arrives; releasing there frees the other route.
      const firstChunkReleases = {
        [Symbol.asyncIterator]() { return this; },
        next: async (value?: unknown) => { try { return await stream.next(value as never); } finally { release(); } },
        return: async (value?: unknown) => { release(); return stream.return(value as never); },
        throw: async (error?: unknown) => { release(); return stream.throw(error); },
      };
      return yield* firstChunkReleases;
    } catch (error) {
      if (error !== PROTECTED_CONFLICT) throw error;
      warnUnisolated($, warning); return yield* next(e);
    } finally {
      deadlineTimer?.cancel(); release();
    }
  });
  on('session.end', ($, e, next) => {
    mainTurns.clear();
    children.clear();
    if (pending.clear()) try { $.ui.log('Some capture releases failed during session cleanup.'); } catch {}
    turnSettings.clear(); warning.sent = false; ownership.clear();
    currentMainTurn = undefined;
    coworkInitialized = false;
    return next(e);
  });
}
