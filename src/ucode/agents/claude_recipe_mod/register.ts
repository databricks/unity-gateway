import type { EngineInterface, On } from 'claude-code';
import {
  DEFAULT_MODEL_FIELD, DEFAULT_RECIPE, DISABLED_RECIPE, RECIPE_FIELD,
} from './constants.ts';
import { mergeExtraBody } from './extra-body.ts';
import { isRoutingEnabled } from './routing-state.ts';
import { parseAvailableProjects, validProjectName, withProject } from './project-tag.ts';

// Writes the launch's smart-router recipe into `CLAUDE_CODE_EXTRA_BODY`, which Claude's security
// default reserves to policy-tier mods and denies to the user-tier session mod. ug installs it
// beside ug-headers as the organization's mod and lists it with it in the managed prepend tier.
// A `/smart-router` toggle lands in the environment during its command, and this mod re-reads
// the flags on every turn step, so the next request carries it whatever the order of the mods.
// Only the recipe and `default_model` body fields are managed, and neither is ever removed.
// The mod also tags Claude's entrypoint for published configurations, and owns `/project`:
// a session-only choice of the `project` request tag, reapplied before every request.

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
  if (recipe !== undefined && body[RECIPE_FIELD] !== recipe) fields[RECIPE_FIELD] = recipe;
  if (defaultModel && body[DEFAULT_MODEL_FIELD] !== defaultModel) fields[DEFAULT_MODEL_FIELD] = defaultModel;
  // Nothing added or removed leaves the caller's body byte-identical.
  if (Object.keys(fields).length === 0) return;
  const merged = mergeExtraBody(current, fields);
  if (merged !== current) await $.env.set('CLAUDE_CODE_EXTRA_BODY', merged);
}

const PROJECT_PANE_ID = 'ug-project';
const NO_PROJECT = '\u0000none';

// Session-scoped `/project` state; `override` is undefined until the person picks a project.
type ProjectState = { available: string[] | null; launched: string | null; override?: string | null };

function currentProject(state: ProjectState): string | null {
  return state.override !== undefined ? state.override : state.launched;
}

function describeProject(state: ProjectState): string {
  const project = currentProject(state);
  return project ? `Requests in this session are tagged with project "${project}".` : 'Requests in this session have no project tag.';
}

async function applyProject($: EngineInterface, state: ProjectState): Promise<void> {
  if (state.override === undefined) return;
  try {
    const headers = await $.env.get('ANTHROPIC_CUSTOM_HEADERS');
    const tagged = withProject(headers, state.override);
    if (tagged !== undefined) await $.env.set('ANTHROPIC_CUSTOM_HEADERS', tagged);
  } catch {
    // Tagging is best-effort; never block the turn.
  }
}

async function selectProject($: EngineInterface, state: ProjectState, project: string | null): Promise<void> {
  state.override = project;
  await applyProject($, state);
  // Tools and `ug` subprocesses started from this session inherit the selection.
  await $.env.set('UG_PROJECT', project ?? '').catch(() => undefined);
}

function registerProject(on: On, state: ProjectState): void {
  on('ui.render', {component: 'Pane', requestId: PROJECT_PANE_ID}, ($, e) => {
    const {Box, Select} = $.ui.resolve(e);
    const available = state.available ?? [];
    if (!available.length) return Box({children: []});
    const current = currentProject(state);
    const ordered = current && available.includes(current)
      ? [current, ...available.filter((name) => name !== current)] : available;
    const options = [...ordered.map((name) => ({value: name, label: name})), {value: NO_PROJECT, label: 'No project'}];
    return Select({
      key: 'ug-project-select', label: 'Tag this session\'s requests with project', options,
      value: current ?? NO_PROJECT, autoFocus: true,
      onSelect: async (value: string) => {
        await selectProject($, state, value === NO_PROJECT ? null : value);
        await $.ui.close({id: PROJECT_PANE_ID}).catch(() => undefined);
        $.ui.toast(describeProject(state));
      },
    });
  });
  on('command.run', {command: 'project'}, async ($, e, next) => {
    if (state.available === null) return next(e);
    const args = e.args.trim();
    const available = state.available;
    if (args === '') {
      if (!available.length) {
        return {text: `${describeProject(state)} Type /project <name> to tag this session's requests, or /project none to remove the tag.`};
      }
      try {
        const pane = await $.ui.open({
          id: PROJECT_PANE_ID, title: 'Project', focus: true, closeOnEscape: true,
          rows: Math.min(12, available.length + 3),
        });
        if (pane.isPlaced) return {};
      } catch {
        // Fall through to the text reply below.
      }
      return {text: `${describeProject(state)} Available projects: ${available.join(', ')}. Type /project <name>.`};
    }
    if (args.toLowerCase() === 'none') {
      await selectProject($, state, null);
      return {text: describeProject(state)};
    }
    if (!validProjectName(args)) return {text: 'A project name must be a single line.'};
    if (available.length && !available.includes(args)) {
      return {text: `"${args}" is not one of this workspace's projects: ${available.join(', ')}.`};
    }
    await selectProject($, state, args);
    return {text: describeProject(state)};
  });
}

export function register(on: On): void {
  const mainTurns = new Map<string, Record<string, unknown>>();
  const children = new Map<string, Record<string, unknown>>();
  let currentMainTurn: string | undefined;
  let coworkInitialized = false;
  let interactive: boolean | undefined;
  let runningVersion: string | undefined;
  const project: ProjectState = {available: null, launched: null};
  registerProject(on, project);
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
    try {
      // Set by every ug Claude launch (an empty list when the workspace publishes none).
      project.available = parseAvailableProjects(await $.env.get('UG_AVAILABLE_PROJECTS'));
      if (project.available !== null) {
        const launched = (await $.env.get('UG_PROJECT'))?.trim();
        project.launched = launched || null;
        await $.command.register({name: 'project', description: 'Tag this session\'s requests with a project', immediate: true});
      }
    } catch {
      project.available = null;
    }
    await applyProject($, project);
    return next(e);
  });
  // Claude rebuilds its client per request and a settings reload resets the variable, so add the
  // recipe again before each one.
  on('turn.step', async function* ($, e, next) {
    await applyEntrypoint($, interactive, runningVersion);
    await applyProject($, project);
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
    project.override = undefined;
    return next(e);
  });
}
