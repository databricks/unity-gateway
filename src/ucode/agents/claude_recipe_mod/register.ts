import type { EngineInterface, On } from 'claude-code';
import {
  DEFAULT_MODEL_FIELD, DEFAULT_RECIPE, DISABLED_RECIPE, RECIPE_FIELD, envBool, isAutoModel,
} from './constants.ts';
import { mergeExtraBody } from './extra-body.ts';
import { isRoutingEnabled } from './routing-state.ts';

// Writes the launch's smart-router recipe into `CLAUDE_CODE_EXTRA_BODY`, which Claude's
// security default denies to the user-tier session mod. Flags are re-read every turn step,
// so a `/smart-router` toggle reaches the next request. ug owns the recipe field and
// `default_model`; every other field is preserved.
// The launch model is read once, at session start — routing off included — and kept for
// reloads, so neither a `/model` switch nor a plugin reload changes it.
interface LaunchModel { value?: string; read?: boolean; gate?: boolean }

// One stable ring key — the store is a persistent per-plugin file — keeps the newest gated
// sessions' snapshots without growing with sessions.
const LAUNCH_MODEL_KEY = 'launch-model';
const LAUNCH_MODEL_KEEP = 8;

interface LaunchSnapshot {id: string; model: string}

function launchSnapshots(raw: unknown): LaunchSnapshot[] {
  // Bad stored JSON reads as empty, so the next capture overwrites it.
  let value = raw;
  if (typeof raw === 'string') {
    try {
      value = JSON.parse(raw);
    } catch {
      return [];
    }
  }
  return Array.isArray(value)
    ? value.filter(
        (entry): entry is LaunchSnapshot =>
          typeof entry === 'object'
          && entry !== null
          && typeof entry.id === 'string'
          && typeof entry.model === 'string',
      )
    : [];
}

async function captureLaunchModel($: EngineInterface, launch: LaunchModel): Promise<void> {
  if (launch.read) return;
  launch.read = true;
  try {
    // The launch's own model beats the session's report: first-prompt routing switches the
    // session before the mod reads it. An Auto launch's marker already carries its main
    // model; an alias with no marker is omitted rather than guessed.
    const reported = await $.env.get('UG_CLAUDE_LAUNCH_MODEL');
    if (typeof reported === 'string' && reported && !isAutoModel(reported)) {
      launch.value = reported;
      return;
    }
    const model = await $.session.model();
    if (typeof model !== 'string' || !model) return;
    if (!isAutoModel(model)) launch.value = model;
  } catch {
    // A session that cannot report its model still starts; the field is just skipped.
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
  launch: LaunchModel,
  flags?: Record<string, unknown> | null,
  cowork = false,
): Promise<void> {
  if (flags === undefined) flags = await routingFlags($);
  const launchModel = await $.env.get('UG_CLAUDE_LAUNCH_MODEL');
  // A ug launch carries routing flags or its launch-model marker; neither means the
  // session is not ug's, and its body is left alone.
  if (flags === null && typeof launchModel !== 'string') return;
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
  if (flags !== null && isRoutingEnabled(flags)) {
    const configured = await $.env.get('SMART_ROUTER_NAME');
    recipe = typeof configured === 'string' && configured.trim() ? configured : DEFAULT_RECIPE;
  } else if (cowork) {
    recipe = DISABLED_RECIPE;
  } else if (flags !== null && RECIPE_FIELD in body) {
    recipe = DISABLED_RECIPE;
  }
  // The model field: sent only by a gated launch that captured one, and dropped from any
  // body ug manages that would keep a stale one instead.
  const fields: Record<string, unknown> = {};
  if (recipe !== undefined && body[RECIPE_FIELD] !== recipe) fields[RECIPE_FIELD] = recipe;
  if (launch.gate && launch.value) {
    if (body[DEFAULT_MODEL_FIELD] !== launch.value) fields[DEFAULT_MODEL_FIELD] = launch.value;
  } else if (DEFAULT_MODEL_FIELD in body) {
    fields[DEFAULT_MODEL_FIELD] = undefined; // Dropped by the JSON merge.
  }
  // Nothing added or removed leaves the caller's body byte-identical.
  if (Object.keys(fields).length === 0) return;
  let merged: string;
  try {
    merged = mergeExtraBody(current, fields);
  } catch {
    return;
  }
  if (merged !== current) await $.env.set('CLAUDE_CODE_EXTRA_BODY', merged);
}

export function register(on: On): void {
  const launch: LaunchModel = {};
  const mainTurns = new Map<string, Record<string, unknown>>();
  const children = new Map<string, Record<string, unknown>>();
  let currentMainTurn: string | undefined;
  let coworkInitialized = false;
  on('env.set', {name: 'SMART_ROUTER_NAME'}, async ($, e, next) => {
    const result = await next(e);
    // Cowork can load its module after session.start and after the policy's first turn.step.
    if (!coworkInitialized && await isCowork($)) {
      const flags = await routingFlags($);
      if (flags) {
        if (currentMainTurn) mainTurns.set(currentMainTurn, flags);
        await apply($, launch, flags, true);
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
    // The gate is a launch property with no mid-session writer (unlike the routing flags),
    // so it is read once here, ahead of apply's early returns, together with the model.
    launch.gate = envBool(await $.env.get('UG_CLAUDE_SEND_DEFAULT_MODEL'));
    if (launch.gate) {
      try {
        // Keyed by session id so reloads preserve the first capture; '' records no model.
        const id = await $.session.id();
        const snapshots = launchSnapshots(await $.store.get(LAUNCH_MODEL_KEY));
        const saved = snapshots.find(snapshot => snapshot.id === id);
        if (saved) {
          launch.read = true;
          launch.value = saved.model || undefined;
        } else {
          await captureLaunchModel($, launch);
          // Read-modify-write is not atomic: two simultaneous starts can drop a snapshot,
          // and that session then falls back to a plain capture on reload.
          await $.store.set(LAUNCH_MODEL_KEY, JSON.stringify(
            [{id, model: launch.value ?? ''}, ...snapshots].slice(0, LAUNCH_MODEL_KEEP),
          ));
        }
      } catch {
        // A store that cannot answer still starts the session: capture plainly.
        await captureLaunchModel($, launch);
      }
    }
    await apply($, launch);
    return next(e);
  });
  // Claude rebuilds its client per request and a settings reload resets the variable, so add the
  // recipe again before each one.
  on('turn.step', async function* ($, e, next) {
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
      await apply($, launch, flags ?? null, true);
    } else {
      await apply($, launch);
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
