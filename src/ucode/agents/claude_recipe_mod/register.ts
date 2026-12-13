import type { EngineInterface, On } from 'claude-code';
import {
  DEFAULT_MODEL_FIELD, DEFAULT_RECIPE, DISABLED_RECIPE, RECIPE_FIELD, envDisabled,
} from './constants.ts';
import { mergeExtraBody } from './extra-body.ts';
import { isRoutingEnabled } from './routing-state.ts';

// Writes the launch's smart-router recipe into `CLAUDE_CODE_EXTRA_BODY`, which Claude's security
// default reserves to policy-tier mods and denies to the user-tier session mod. ug installs it
// beside ug-headers as the organization's mod and lists it with it in the managed prepend tier.
// A `/smart-router` toggle lands in the environment during its command, and this mod re-reads
// the flags on every turn step, so the next request carries it whatever the order of the mods.
// Only the recipe and default-model fields in the request body are managed: a ug launch —
// routed or carrying its default-model marker — gains `default_model` from the marker, while
// other fields and sessions ug did not launch are left untouched. The mod also tags Claude's
// entrypoint for published configurations, which enable the recipe mod without the
// launch-header mod.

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

async function applyEntrypoint($: EngineInterface, interactive: boolean | undefined, version: string | undefined): Promise<void> {
  try {
    const headers = await $.env.get('ANTHROPIC_CUSTOM_HEADERS');
    const tagged = withEntrypoint(headers, interactive, version);
    if (tagged !== undefined) await $.env.set('ANTHROPIC_CUSTOM_HEADERS', tagged);
  } catch {
    // Attribution is best-effort; never block the recipe or the turn.
  }
}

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
      const controls = JSON.parse(await $.fs.read(sessionFile));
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

async function apply(
  $: EngineInterface,
  flags?: Record<string, unknown> | null,
  recordDisabledRecipe = false,
): Promise<void> {
  if (flags === undefined) flags = await routingFlags($);
  const routed = flags !== null;
  const defaultModel = await $.env.get('UG_CLAUDE_DEFAULT_MODEL');
  // A ug launch carries routing flags or its default-model marker; neither means the
  // session is not ug's, and its body is left alone. The marker is inherited by a plain
  // claude subprocess of a ug session, which counts as part of that session.
  if (!routed && typeof defaultModel !== 'string') return;
  const current = await $.env.get('CLAUDE_CODE_EXTRA_BODY');
  let body: Record<string, unknown>;
  try {
    const parsed: unknown = current ? JSON.parse(current) : {};
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return;
    body = parsed;
  } catch {
    return; // A caller body that is not a JSON object is left alone.
  }
  // The recipe: a routed session carries one, a disabled session only rewrites one already
  // there, and a body ug never routed gains none.
  let recipe: string | undefined;
  if (routed && isRoutingEnabled(flags)) {
    const configured = await $.env.get('SMART_ROUTER_NAME');
    recipe = typeof configured === 'string' && configured.trim() ? configured : DEFAULT_RECIPE;
  } else if (routed && recordDisabledRecipe) {
    // Explicit task controls record off even when a settings reload dropped the recipe field;
    // a session carrying only the marker never routed, so nothing is recorded for it.
    recipe = DISABLED_RECIPE;
  } else if (routed && RECIPE_FIELD in body) {
    recipe = DISABLED_RECIPE;
  }
  // The default-model field is the launch's marker, which ug resolves from the session's
  // settings; an empty marker or the opt-out drops any inherited field.
  const fields: Record<string, unknown> = {};
  if (recipe !== undefined && body[RECIPE_FIELD] !== recipe) fields[RECIPE_FIELD] = recipe;
  if (!envDisabled(await $.env.get('UG_CLAUDE_SEND_DEFAULT_MODEL')) && typeof defaultModel === 'string' && defaultModel) {
    if (body[DEFAULT_MODEL_FIELD] !== defaultModel) fields[DEFAULT_MODEL_FIELD] = defaultModel;
  } else if (DEFAULT_MODEL_FIELD in body) {
    fields[DEFAULT_MODEL_FIELD] = undefined; // Dropped by the JSON merge.
  }
  // Nothing added or removed leaves the caller's body byte-identical.
  if (Object.keys(fields).length === 0) return;
  const merged = mergeExtraBody(current, fields);
  if (merged !== current) await $.env.set('CLAUDE_CODE_EXTRA_BODY', merged);
}

export function register(on: On): void {
  const mainTurns = new Map<string, Record<string, unknown>>();
  const children = new Map<string, Record<string, unknown>>();
  let currentMainTurn: string | undefined;
  let coworkInitialized = false;
  let interactive: boolean | undefined;
  let runningVersion: string | undefined;
  on('env.set', {name: 'SMART_ROUTER_NAME'}, async ($, e, next) => {
    const result = await next(e);
    // Cowork can load its module after session.start and after the policy's first turn.step.
    if (!coworkInitialized && await isCowork($)) {
      const flags = await routingFlags($);
      if (flags) {
        if (currentMainTurn) mainTurns.set(currentMainTurn, flags);
        await apply($, flags, true);
        coworkInitialized = true;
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
    interactive = typeof e.isInteractive === 'boolean' ? e.isInteractive : undefined;
    try {
      runningVersion = (await $.session.version()).version;
    } catch {
      runningVersion = undefined;
    }
    await applyEntrypoint($, interactive, runningVersion);
    await apply($);
    return next(e);
  });
  // Claude rebuilds its client per request and a settings reload resets the variable, so add the
  // recipe again before each one.
  on('turn.step', async function* ($, e, next) {
    await applyEntrypoint($, interactive, runningVersion);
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
      await apply($, flags ?? null, true);
    } else {
      await apply($);
    }
    return yield* next(e);
  });
  on('session.end', ($, e, next) => {
    mainTurns.clear();
    children.clear();
    currentMainTurn = undefined;
    coworkInitialized = false;
    return next(e);
  });
}
