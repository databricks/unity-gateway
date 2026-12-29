import type { On, PluginOptions } from 'claude-code'
import { autoTarget, matchesAutoModel, type AutoPicker } from './auto-model.ts'
import { isRoutingEnabled } from './routing-state.ts'

type NumericDetails = Record<string, number>
export type ExplanationModel = {
  id: string; name: string; selected: boolean; considered: boolean; reason: string
  qualityEstimate?: number; estimatedCostUsd?: number; routingScore?: number
  components?: NumericDetails; differenceFromWinner?: NumericDetails
}
export type RoutingExplanation = {
  selectedModel: string; summary: string; taskUnderstanding: string[]; models: ExplanationModel[]
  formula?: string
}
type RoutingRecord = {
  name: string; title: string; model: string; canonicalModel?: string; rationale: string; seconds?: number
  sessionId?: string; effort?: string; explanationSummary?: string; decisionId?: string
  prompt?: string
  spawned?: { agentId: string; model?: string; background: boolean; effort?: string }
  exactLaunch?: true
}

function discardBrief(record: RoutingRecord | undefined): void {
  if (!record) return
  delete record.prompt
}

const MAX_EXPLANATION_BYTES = 64 * 1024
// Effort levels Claude's Agent input accepts; a router value outside this set is
// dropped rather than risking the child launch with an unknown level.
const CLAUDE_EFFORT_LEVELS: readonly string[] = ['low', 'medium', 'high', 'xhigh', 'max']
// The levels the mod itself forwards: the Python gate emits only these, so a
// record from any other source leaves the spawn untouched.
const ROUTED_SPAWN_EFFORT_LEVELS: readonly string[] = ['low', 'medium', 'high']
export const claudeEffort = (value: unknown): string | undefined =>
  typeof value === 'string' && CLAUDE_EFFORT_LEVELS.includes(value) ? value : undefined
const MAX_BRIEF_CHARS = 200_000
export const VERBATIM_BRIEF_NOTE = 'Parent note:'
// The task must be the user's own request as recorded by this session's prompt events.
// The task file's UserPromptSubmit runs when the model takes the prompt, never
// mid-turn, so submissions queue in the order the engine will take them and each
// main turn begins by taking the next one: a completion notice or the watchdog's
// inspection holds the queue's place without displacing the request, and a user
// request becomes the remembered request on the turn that takes it.
type SessionSubmission = { request: boolean; text?: string }
let sessionUserPrompt: string | undefined
let queuedSubmissions: SessionSubmission[] = []
let activeMainTurn: string | undefined
let mainTurnActive = false
export function resetSessionUserPrompt(): void {
  sessionUserPrompt = undefined
  queuedSubmissions = []
  mainTurnActive = false
  activeMainTurn = undefined
}
// A whole, well-formed notification envelope whose tool-use id names a spawn this
// session routed, matching the task file's synthetic_prompt rule: it answers an
// earlier request rather than starting one, so it never becomes the remembered
// request. Text a person types or pastes never matches a routed spawn.
const ROUTED_TASK_NOTIFICATION = /^\s*<task-notification>\s*<task-id>[^<]+<\/task-id>\s*<tool-use-id>([A-Za-z0-9_-]+)<\/tool-use-id>[\s\S]*<\/task-notification>\s*$/
// Every main-thread orchestrated spawn's tool-use id, noted before routing decides
// anything, matching the task file's note_spawn: a fork or resume spawn, or one the
// routing gates skip, still has its completion notice recognised.
const spawnedToolUses = new Set<string>()
export function noteSpawnedToolUse(toolUseId: unknown): void {
  if (typeof toolUseId !== 'string' || !toolUseId) return
  spawnedToolUses.delete(toolUseId)
  spawnedToolUses.add(toolUseId)
  if (spawnedToolUses.size > 256) spawnedToolUses.delete(spawnedToolUses.values().next().value!)
}
export function isRoutedTaskNotification(text: unknown): boolean {
  if (typeof text !== 'string') return false
  const routed = ROUTED_TASK_NOTIFICATION.exec(text)
  return routed !== null && spawnedToolUses.has(routed[1])
}
export function rememberSessionUserPrompt(text: unknown): void {
  const clean = typeof text === 'string' ? text.trim() : ''
  if (!clean) return
  if (mainTurnActive) queuedSubmissions.push({ request: true, text: clean })
  else {
    // A submission with no running turn starts its own; queued entries were never
    // taken by a turn, so the fresh request replaces them rather than going stale.
    sessionUserPrompt = clean
    queuedSubmissions.length = 0
  }
}
export function rememberSessionAuxPrompt(): void {
  // A completion notice or the watchdog's inspection turn runs between user turns;
  // it never becomes the request, but mid-turn it still holds the queue's order.
  if (mainTurnActive) queuedSubmissions.push({ request: false })
}
export function beginSessionUserTurn(turnId: string | undefined, agentId?: string): void {
  if (agentId) return
  if (mainTurnActive && activeMainTurn === turnId) return
  activeMainTurn = turnId
  mainTurnActive = true
  const next = queuedSubmissions.shift()
  if (next?.request && next.text !== undefined) sessionUserPrompt = next.text
}
export async function readSessionUserTask(io: {
  sessionId: () => Promise<string>; controls: () => Promise<string | undefined>; read: (path: string) => Promise<string>
}): Promise<string | undefined> {
  try {
    const sessionId = await io.sessionId()
    const controls = await io.controls()
    if (!controls || !sessionId) return undefined
    const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(sessionId))
    const suffix = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('').slice(0, 32)
    const parent = controls.slice(0, Math.max(controls.lastIndexOf('/'), controls.lastIndexOf('\\')) + 1)
    return (await io.read(`${parent}orchestrator-task-${suffix}`)).trim()
  } catch {
    return undefined
  }
}
const routedBrief = (brief: unknown, original: unknown, task: unknown): string | undefined => {
  if (typeof brief !== 'string' || brief.length > MAX_BRIEF_CHARS
      || typeof original !== 'string' || !original.trim() || typeof task !== 'string' || !task.trim()) return undefined
  const suffix = `\n\n${VERBATIM_BRIEF_NOTE} ${original.trim()}`
  return brief.endsWith(suffix) && brief.slice(0, -suffix.length).trim() === task.trim() ? brief : undefined
}
const isObject = (value: unknown): value is Record<string, any> =>
  Boolean(value && typeof value === 'object' && !Array.isArray(value))
function hasLegacyRoutingHook(settings: unknown, tool: string): boolean {
  if (!isObject(settings) || settings.disableAllHooks === true || !isObject(settings.hooks)) return false
  const groups = settings.hooks.PreToolUse
  return Array.isArray(groups) && groups.some(group => {
    if (!isObject(group) || !Array.isArray(group.hooks)) return false
    if (typeof group.matcher === 'string' && group.matcher && group.matcher !== '*') {
      try { if (!new RegExp(group.matcher).test(tool)) return false } catch { return false }
    }
    return group.hooks.some((hook: unknown) => isObject(hook) && hook.type === 'command'
      && typeof hook.command === 'string'
      && /(?:^|\s)['"]?claude-router-hook['"]?\s+['"]?route-subagent['"]?(?=\s|$)/.test(hook.command))
  })
}

// The spawn's routing budget, covering root publication, the settings read and the router.
const SPAWN_ROUTE_BUDGET_MS = 10000
// Time to mark a call so a retained legacy hook cannot route it again.
const ROUTER_MARK_RESERVE_MS = 2000
// Interpreter startup, which the hook's own clock does not include.
const HOOK_STARTUP_ALLOWANCE_MS = 3000
// The longest the settings read may hold a call.
const SETTINGS_WAIT_CAP_MS = 5000
// Routing keeps this much time ahead of the settings read.
const ROUTE_WINDOW_MS = SPAWN_ROUTE_BUDGET_MS / 2
// Shared log text and warning line for a call that falls back.
const FALLBACK_LOG = 'Smart Router could not route this subagent; using its original settings.'
export const FAIL_CLOSED_REVISION = 'subagent_orch_v0_router_policies_v2_fail_closed'
export const ROUTER_SPAWN_FAILURE_REASON = 'Smart Router could not select a model for this agent; handle the task directly instead.'
export const REVIEW_ROUTER_FAILURE_REASON = "Smart Router could not select a reviewer; the fallback would use this session's root model. Review the task in this session."
const DENIED_LOG = 'Smart Router could not route this subagent; the spawn was denied.'
const ROUTER_WARNING = /^Smart Router could not route subagent:/m

// Without a start clock every call gets five seconds.
async function routeBudgetLeft($: any, start: number | undefined): Promise<number> {
  const current = await now($)
  if (start === undefined) return SPAWN_ROUTE_BUDGET_MS / 2
  // A lost clock still leaves the marker reserve.
  if (current === undefined || current < start) return ROUTER_MARK_RESERVE_MS
  return Math.max(0, SPAWN_ROUTE_BUDGET_MS - (current - start))
}

// Whether the budget had ended when the router returned; a lost clock counts as ended.
async function routeWindowEnded($: any, start: number): Promise<boolean> {
  const current = await now($)
  return current === undefined || current - start > SPAWN_ROUTE_BUDGET_MS
}

// The gate for a routed spawn's visible effects. It is checked after the last await before the
// effect, so a read that runs past the cutoff cannot show a pick the hook already discarded.
async function cutoffHolds($: any, start: number | undefined): Promise<boolean> {
  return start === undefined || !(await routeWindowEnded($, start))
}

async function legacyHookMayBeRegistered($: any, tool: string, waitMs: number): Promise<boolean> {
  let timer: { cancel: () => void } | undefined
  try {
    if (typeof $.settings?.read !== 'function') return true
    const deadline = new Promise<undefined>((resolve) => {
      timer = $.clock.after(waitMs, () => resolve(undefined))
    })
    const read = Promise.resolve().then(() => $.settings.read())
    const settings = await Promise.race([read, deadline])
    return isObject(settings) ? hasLegacyRoutingHook(settings, tool) : true
  } catch {
    return true
  } finally {
    timer?.cancel()
  }
}

export const safeText = (value: unknown, limit: number): string | undefined => {
  if (typeof value !== 'string') return undefined
  const clean = value
    .replace(/\u001b\[[0-?]*[ -/]*[@-~]/g, '')
    .replace(/[\u0000-\u001f\u007f-\u009f]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .slice(0, limit)
  return clean || undefined
}

const safeNumber = (value: unknown, nonNegative = false): number | undefined =>
  typeof value === 'number' && Number.isFinite(value) && Math.abs(value) <= 1e12 && (!nonNegative || value >= 0)
    ? value : undefined

function numericDetails(value: unknown): NumericDetails | undefined {
  if (!isObject(value) || Object.keys(value).length > 8) return undefined
  const entries = Object.entries(value)
  if (entries.some(([key, number]) => !/^[A-Za-z][A-Za-z0-9_. -]{0,63}$/.test(key)
      || safeNumber(number) === undefined)) return undefined
  return Object.fromEntries(entries as [string, number][])
}

const unwrapGatewayModel = (model: string): string =>
  model.replace(/^anthropic-aigw-[0-9a-fA-F]{7,8}-(?=.)/, '')

const explanationModelId = (model: string): string => {
  const original = unwrapGatewayModel(model)
  if (original.startsWith('system.ai.')) return original.slice('system.ai.'.length).replace(/\[1m\]$/, '')
  // Explanation IDs preserve every catalog suffix; execution matching below also accepts
  // native [1m] expansion on dotted model versions such as main.default.claude-sonnet-4.5.
  return original.split('.').length >= 3 ? original : original.replace(/\[1m\]$/, '')
}

const canonicalModel = (model: string): string => {
  const original = model.replace(/^anthropic-aigw-[0-9a-fA-F]{8}-/, '')
  if (original.startsWith('system.ai.')) return original.slice('system.ai.'.length).replace(/\[1m\]$/, '')
  return original.split('.').length === 3 ? original : original.replace(/\[1m\]$/, '')
}

// A catalog name may contain literal brackets, so exact IDs win; otherwise a trailing [1m]
// is Claude Code's 1M-context hint, which the gateway's explanation omits.
const explanationAliases = (models: readonly string[]): Map<string, string> => {
  const ids = models.map(explanationModelId)
  const aliases = new Map(ids.map((id) => [id, id]))
  for (const id of ids) {
    const bare = id.replace(/\[1m\]$/, '')
    if (!aliases.has(bare)) aliases.set(bare, id)
  }
  return aliases
}

// Claude Code drops a trailing [1m] as a context-size tag, so a receipt names the selection
// without it and never adds one. An exact match is required when the route reports a literal
// `<name>[1m]` service offered beside `<name>`: that launch reached the other service.
const launchedSelected = (selected: string, launched: string, exact = false): boolean => {
  if (exact) return unwrapGatewayModel(launched) === unwrapGatewayModel(selected)
  const [want, got] = [canonicalModel(selected), canonicalModel(launched)]
  return got === want || got === want.replace(/\[1m\]$/, '')
}

function matchesIdentityFields(value: Record<string, any>, sessionId?: string, toolUseId?: string): boolean {
  for (const [field, expected] of [['session_id', sessionId], ['tool_use_id', toolUseId]] as const) {
    const actual = value[field]
    if (actual != null && (typeof actual !== 'string' || actual.length > 256 || actual !== expected)) return false
  }
  return true
}

function matchesRequestIdentity(value: unknown, sessionId?: string, toolUseId?: string): boolean {
  if (!isObject(value)) return true
  return [value, value.evidence].every((source) => !isObject(source)
    || matchesIdentityFields(source, sessionId, toolUseId))
}

export function parseRoutingExplanation(
  value: unknown, routedModel: string, sessionId?: string, toolUseId?: string, offeredModels?: readonly string[],
): RoutingExplanation | undefined {
  if (!isObject(value)) return undefined
  const serialized = JSON.stringify(value)
  if (Object.keys(value).length > 32 || new TextEncoder().encode(serialized).byteLength > MAX_EXPLANATION_BYTES
      || !matchesRequestIdentity(value, sessionId, toolUseId)) return undefined
  const selectedModel = value.selected_model
  const summary = safeText(value.summary, 2000)
  const aliases = explanationAliases([routedModel, ...(offeredModels ?? [])])
  if (typeof selectedModel !== 'string' || selectedModel.trim() !== selectedModel
      || !/^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,159}$/.test(selectedModel)
      || aliases.get(selectedModel) !== explanationModelId(routedModel) || !summary
      || !Array.isArray(value.models) || value.models.length < 1
      || !Array.isArray(value.task_understanding) || value.task_understanding.length > 8) return undefined

  const taskUnderstanding = value.task_understanding.map((item: unknown) => safeText(item, 240))
  if (taskUnderstanding.some((item: string | undefined) => !item)) return undefined
  const ids = new Set<string>()
  const models: ExplanationModel[] = []
  for (const candidate of value.models) {
    if (!isObject(candidate)) return undefined
    const id = candidate.id
    const name = safeText(candidate.name, 128)
    const reason = safeText(candidate.reason, 1200)
    if (typeof id !== 'string' || id.trim() !== id
        || !/^[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,159}$/.test(id) || ids.has(id)
        || !name || !reason || typeof candidate.selected !== 'boolean'
        || typeof candidate.considered !== 'boolean' || (candidate.selected && !candidate.considered)) return undefined
    ids.add(id)
    const qualityEstimate = candidate.quality_estimate === undefined ? undefined : safeNumber(candidate.quality_estimate)
    const estimatedCostUsd = candidate.estimated_cost_usd === undefined ? undefined : safeNumber(candidate.estimated_cost_usd, true)
    const routingScore = candidate.routing_score === undefined ? undefined : safeNumber(candidate.routing_score)
    const components = candidate.components === undefined ? undefined : numericDetails(candidate.components)
    const differenceFromWinner = candidate.difference_from_winner === undefined
      ? undefined : numericDetails(candidate.difference_from_winner)
    if ((candidate.quality_estimate !== undefined && qualityEstimate === undefined)
        || (candidate.estimated_cost_usd !== undefined && estimatedCostUsd === undefined)
        || (candidate.routing_score !== undefined && routingScore === undefined)
        || (candidate.components !== undefined && components === undefined)
        || (candidate.difference_from_winner !== undefined && differenceFromWinner === undefined)) return undefined
    models.push({ id, name, reason, selected: candidate.selected, considered: candidate.considered,
      qualityEstimate, estimatedCostUsd, routingScore, components, differenceFromWinner })
  }
  if (models.filter((model) => model.selected).length !== 1
      || !models.some((model) => model.id === selectedModel && model.selected)) return undefined
  if (offeredModels) {
    const offeredIds = new Set(offeredModels.map(explanationModelId))
    const resolved = new Set([...ids].map((id) => aliases.get(id)))
    if (ids.size !== offeredIds.size || [...offeredIds].some((id) => !resolved.has(id))) return undefined
  }
  const formula = value.formula === undefined ? undefined : safeText(value.formula, 500)
  if (value.formula !== undefined && !formula) return undefined
  return { selectedModel, summary, taskUnderstanding: taskUnderstanding as string[], models, formula }
}

const children = new Map<string, RoutingRecord>()
export const routedModels = {
  started(record: RoutingRecord) { children.set(record.spawned!.agentId, record) },
  record(agentId?: string) { return agentId ? children.get(agentId) : undefined },
  model(agentId?: string) {
    const child = agentId ? children.get(agentId) : undefined
    const resolved = child?.spawned?.model
    // Child requests use the receipt only when it names the selection; an exact route keeps
    // the selected literal name.
    const same = child && resolved && (child.exactLaunch
      ? launchedSelected(child.model, resolved, true) : canonicalModel(resolved) === canonicalModel(child.model))
    return same ? resolved : child?.model
  },
  reset() { children.clear() },
}

// Names that read as human first names or common surnames are excluded: they sit
// next to real collaborators in a transcript and read as people, not labels.
export const ANIMALS: readonly string[] = [
  'Albatross', 'Alpaca', 'Antelope', 'Armadillo', 'Axolotl', 'Badger', 'Beaver', 'Bison', 'Bobcat', 'Bufo', 'Camel',
  'Capybara', 'Caribou', 'Cheetah', 'Chinchilla', 'Chipmunk', 'Cormorant', 'Cougar', 'Coyote', 'Crow', 'Deer',
  'Dingo', 'Dolphin', 'Donkey', 'Eagle', 'Elephant', 'Elk', 'Falcon', 'Ferret', 'Flamingo', 'Frog', 'Gazelle',
  'Gecko', 'Giraffe', 'Goat', 'Gopher', 'Gorilla', 'Hamster', 'Hedgehog', 'Heron', 'Hippo', 'Horse',
  'Hyena', 'Ibex', 'Ibis', 'Iguana', 'Impala', 'Jaguar', 'Kangaroo', 'Kestrel', 'Kiwi', 'Koala',
  'Lemur', 'Leopard', 'Lion', 'Lynx', 'Magpie', 'Manatee', 'Marmot', 'Meerkat', 'Mink', 'Mole',
  'Mongoose', 'Moose', 'Mouse', 'Narwhal', 'Ocelot', 'Okapi', 'Orca', 'Osprey', 'Otter', 'Owl',
  'Panda', 'Pangolin', 'Parrot', 'Pelican', 'Penguin', 'Platypus', 'Porcupine', 'Possum', 'Puffin', 'Puma',
  'Quokka', 'Rabbit', 'Raccoon', 'Reindeer', 'Rhino', 'Seal', 'Sloth', 'Squirrel', 'Tapir', 'Tiger',
  'Toucan', 'Vole', 'Walrus', 'Warthog', 'Weasel', 'Whale', 'Wildebeest', 'Wombat', 'Yak', 'Zebra',
]

// The router's canonical id names the selected model; without one (an older server) the id
// is shown as recorded, never reshaped.
export const modelName = (model: string, canonical?: string): string => canonical || unwrapGatewayModel(model)
// The canonical id also names the launch when it is the selected model.
export const launchedName = (
  selected: string, launched: string, exact: boolean | undefined, canonical?: string,
): string => canonical && launchedSelected(selected, launched, exact) ? canonical : modelName(launched)
// The selected model is only a prediction until the spawn receipt names the launched one.
const differs = (selected: string, launched: string, exact: boolean | undefined): boolean =>
  !launchedSelected(selected, launched, exact)
// The launch line of a card: the launched model, flagged when it is not the selected one.
const launchNote = (
  selected: string, launched: string | undefined, exact: boolean | undefined, canonical?: string,
): string => {
  if (!launched) return 'Launch model not reported; labels cannot be verified'
  return differs(selected, launched, exact)
    ? `⚠ Launched Model: ${modelName(launched)} (differs from the selected model)`
    : `Launched Model: ${launchedName(selected, launched, exact, canonical)}`
}
// Flags a launch that is not the selected model.
const mismatchNote = (selected: string, launched: string, exact: boolean | undefined, canonical?: string): string =>
  differs(selected, launched, exact) ? ` ⚠ selected ${modelName(selected, canonical)}` : ''
const taskLabel = (record: RoutingRecord): string => {
  const launched = record.spawned?.model
  if (!launched) return `${record.name} — ${modelName(record.model, record.canonicalModel)} (selected, launch pending)`
  return `${record.name} — ${launchedName(record.model, launched, record.exactLaunch, record.canonicalModel)}`
    + mismatchNote(record.model, launched, record.exactLaunch, record.canonicalModel)
}
// The selection label is only a prediction until the spawn receipt arrives.
const heading = (record: RoutingRecord): string =>
  `${record.name} · ${modelName(record.model, record.canonicalModel)} · ${record.title}`
// A neutral task title: the prompt's first sentence, so a description a model wrote around the
// model it was asked to use is only a fallback when the prompt is empty.
const taskTitle = (input: Record<string, any>): string =>
  safeText(input.prompt, 400)?.split(/(?<=[.!?])\s/)[0].replace(/[.!?]+$/, '').slice(0, 60).trim()
  || safeText(input.description, 60) || 'Subagent task'
type RoutedDisplay = {
  session_id: string; agent_id: string; name: string; description: string
  animal: string; title: string; selected: string; launched: string; exact?: true; canonical?: string
}
// The receipt-backed label: the launched model, flagged when the selection differs.
const receiptLabel = (
  d: Pick<RoutedDisplay, 'animal' | 'title' | 'selected' | 'launched' | 'exact' | 'canonical'>,
): string => `${d.animal} · ${launchedName(d.selected, d.launched, d.exact, d.canonical)} · ${d.title}`
  + mismatchNote(d.selected, d.launched, d.exact, d.canonical)
const quotedDescriptionEnd = (text: string, description: string): number => {
  const prefix = 'Agent "'
  if (!text.startsWith(prefix)) return -1
  let closingQuote = -1
  let quote = text.indexOf('"', prefix.length)
  while (quote >= 0) {
    const candidate = safeText(text.slice(prefix.length, quote), 1000)
    const after = text[quote + 1]
    // A mismatched prefix cannot become the recorded description at a later quote.
    if (candidate && !description.startsWith(candidate)) break
    // Embedded quotes may match a prefix; prefer the full heading when it is present.
    if (candidate && (!after || /[^\p{L}\p{N}_]/u.test(after))) {
      closingQuote = quote
      if (candidate === description) break
    }
    quote = text.indexOf('"', quote + 1)
  }
  return closingQuote
}
export const routedDisplays: {
  sessionId?: string; root?: string; records: Map<string, RoutedDisplay>
} = { records: new Map() }
export const savedRoutedDisplay = (value: unknown, sessionId: string): RoutedDisplay | undefined => {
  if (!value || typeof value !== 'object' || Array.isArray(value)
      || !('session_id' in value) || value.session_id !== sessionId
      || !('agent_id' in value) || typeof value.agent_id !== 'string' || !value.agent_id
      || !('name' in value) || !('description' in value)) return undefined
  const [name, description, animal, title, selected, launched, canonical] =
    ['name', 'description', 'animal', 'title', 'selected', 'launched', 'canonical']
      .map((key) => safeText((value as Record<string, unknown>)[key], key === 'description' ? 1000 : 240))
  return name && description && animal && title && selected && launched
    ? { session_id: sessionId, agent_id: value.agent_id, name, description, animal, title, selected, launched,
        ...(canonical ? { canonical } : {}),
        ...('exact' in value && value.exact === true ? { exact: true as const } : {}) } : undefined
}
// Claude's own spinner glyphs, played forwards then back as Claude does.
const SPINNER_GLYPHS = ['·', '✢', '✳', '✶', '✻', '✽']
const SPINNER = [...SPINNER_GLYPHS, ...SPINNER_GLYPHS.slice(1, -1).reverse()]
const SPINNER_INTERVAL_MS = 100

// The timer is cosmetic: without a clock it is omitted rather than blocking routing.
async function now($: any): Promise<number | undefined> {
  try {
    return await $.clock.now()
  } catch {
    return undefined
  }
}
async function secondsSince($: any, start: number | undefined): Promise<number | undefined> {
  const current = start === undefined ? undefined : await now($)
  return current === undefined || start === undefined ? undefined : Math.max(0, current - start) / 1000
}

// The selected model with its routing time, then the reason. Labels recede so the routed
// model, in the status band's ON green, stands out; the time is omitted without a clock.
const selection = ($: any, e: any, record: RoutingRecord, arrow: string, reasonPadding: number) => {
  const { Box, Text } = $.ui.resolve(e)
  const lines = [Box({
    flexDirection: 'row',
    children: [
      Text({ dimColor: true, children: [`${arrow}Selected Model: `] }),
      Text({ color: 'green', bold: true, children: [modelName(record.model, record.canonicalModel)] }),
      ...(record.seconds === undefined ? [] : [
        Text({ dimColor: true, children: [` (routed in ${record.seconds.toFixed(1)}s)`] }),
      ]),
    ],
  })]
  // Effort mirrors the model pair: the proposal sits beside the selected model until the
  // launch, whose receipt level then replaces it beside the launched model. The level
  // attached to the spawn is the one the record carried, so the two never differ here.
  if (record.effort && !record.spawned) {
    lines.push(Box({
      paddingLeft: reasonPadding,
      children: [Text({ children: [
        Text({ dimColor: true, children: ['Selected Effort: '] }),
        record.effort,
      ] })],
    }))
  }
  if (record.spawned) {
    const launched = record.spawned.model
    lines.push(Box({ paddingLeft: reasonPadding, children: [Text({
      color: launched && !differs(record.model, launched, record.exactLaunch) ? undefined : 'red',
      children: [launchNote(record.model, launched, record.exactLaunch, record.canonicalModel)],
    })] }))
    if (record.spawned.effort) {
      lines.push(Box({
        paddingLeft: reasonPadding,
        children: [Text({ children: [
          Text({ dimColor: true, children: ['Launched Effort: '] }),
          record.spawned.effort,
        ] })],
      }))
    }
  }
  if (record.rationale) {
    lines.push(Box({
      paddingLeft: reasonPadding,
      children: [Text({ children: [Text({ dimColor: true, children: ['Reason: '] }), record.rationale] })],
    }))
  }
  return lines
}

// Use the neutral title; the written description may name an overridden model.
const card = ($: any, e: any, record: RoutingRecord) => {
  const { Box, Text } = $.ui.resolve(e)
  return Box({
    flexDirection: 'column',
    paddingLeft: 2,
    marginBottom: 1,
    children: [
      Text({ bold: true, children: [taskLabel(record)] }),
      Text({ dimColor: true, children: ['Task request: ', record.title] }),
      ...selection($, e, record, '↳ ', 2),
    ],
  })
}

const routing: { options?: PluginOptions; autoModels?: readonly string[]; auto?: AutoPicker; waitForRoot?: ($: any) => Promise<void> | undefined } = {}
const names = new Map<string, string>()
const unusedNames = [...ANIMALS]
// Calls waiting on the router, by when routing started, shown with a spinner and timer.
const pending = new Map<string, number | undefined>()
// Claude folds parallel Agent rows into its own block, which no hook reaches, so a call
// that was routing alongside another is drawn as a card above the parent's next reply.
// A lone call keeps its decision under its own row.
const grouped = new Set<string>()
const records = new Map<string, RoutingRecord>()
type SpawnEffortLookup =
  | { kind: 'unknown' }
  | { kind: 'none' }
  | { kind: 'spawned'; effort?: string }
export const routedSpawnEffort = (sessionId: string, toolUseId: string): SpawnEffortLookup => {
  const record = records.get(toolUseId)
  if (record?.sessionId !== sessionId) return { kind: 'unknown' }
  return record.spawned?.effort
    ? { kind: 'spawned', effort: record.spawned.effort }
    : { kind: 'none' }
}
export const routedSessionDir = (root: string, sessionId: string): string =>
  `${root}/${encodeURIComponent(sessionId)}`
export const effortReceiptPath = (root: string, sessionId: string, toolUseId: string): string =>
  `${routedSessionDir(root, sessionId)}/effort-${encodeURIComponent(toolUseId)}.json`
// Calls the router has already been asked about, so a failed answer is not asked for again.
const attempted = new Set<string>()
// Refusals by tool_use_id, so a call the stream rewrite routed is still refused at tool.call;
// each goes with its `attempted` mark when the calling agent's turn ends.
const denials = new Map<string, { reason: string; owner: string }>()
export const BRIEF_NOT_ATTACHED_DENY = "Smart Router could not attach the user's request to this "
  + "brief. Re-spawn now with the user's full request written into the prompt, followed by your note."

// A composed brief the spawn cannot carry is refused rather than letting the child start from a
// bare note the router never saw. The hook composes a brief only on a turn that promised the
// attach, so a held brief always means the spawn must not run as written.
function refuseUnattachedBrief(id: string, owner: string): string {
  denials.set(id, { reason: BRIEF_NOT_ATTACHED_DENY, owner })
  return BRIEF_NOT_ATTACHED_DENY
}
// Owners refused for a held brief this turn. Every later owner route call of the turn sends
// _brief_retry, so the hook composes nothing and the router routes the exact text the child
// receives: no composed brief is ever refused again, so no loop can form. An owner refused in a
// step joins this set at its next turn.step, so the refusing step's parallel siblings are still
// refused. Cleared at turn end.
const briefRetry = new Set<string>()
const pendingRetry = new Set<string>()
export function promoteBriefRetry(agentId: string | undefined): void {
  const owner = agentId ?? ''
  if (pendingRetry.delete(owner)) briefRetry.add(owner)
}
// Explorer roles match Python's EXPLORER_SPAWN_ROLES in smart_routing/orchestrator.py; a test pins them
// equal. A spawn is an explorer only when every role it names is one, as in _is_explorer_spawn.
export const EXPLORER_SPAWN_ROLES: readonly string[] = ['explorer', 'explore']
export function isForkOrResume(input: { subagent_type?: unknown; subagentType?: unknown; fork?: unknown; resume?: unknown }): boolean {
  return input.fork === true || input.subagentType === 'fork' || input.subagent_type === 'fork'
    || (typeof input.resume === 'string' && input.resume.length > 0)
}

// Explorers, forks and resumed agents bypass the brief path, so they never send the retry.
function isRoutedOwnerSpawn(input: Record<string, unknown>): boolean {
  const roles = ['subagent_type', 'agent_type'].flatMap(field => {
    const value = input[field]
    return typeof value === 'string' && value.trim() ? [value.split(':').pop()!.trim().toLowerCase()] : []
  })
  const explorer = roles.length > 0 && roles.every(role => EXPLORER_SPAWN_ROLES.includes(role))
  return !explorer && !isForkOrResume(input)
}
// The reply each batch is drawn above.
const anchors = new Map<string, string[]>()
// Replies already drawn before a batch was routed are never its anchor.
const seen = new Set<string>()


// Grouped calls not yet drawn, in call order. They live outside registration so the
// register module's one turn.complete handler can drop them.
const cards = { unplaced: [] as string[] }

// An aborted turn draws no reply, so its calls must not reach a later turn. A turn that
// merely ends, as when the reply waits on a background agent, keeps them.
export function endSubagentRoutingTurn(aborted: boolean, agentId?: string): void {
  // A refused spawn never ran, so nothing waits on it after its agent's turn. Only that
  // agent's refusals go, together with their attempted marks, so a retry is routed again.
  const owner = agentId ?? ''
  briefRetry.delete(owner)
  pendingRetry.delete(owner)
  for (const [id, denial] of denials) {
    if (denial.owner !== owner) continue
    denials.delete(id)
    attempted.delete(id)
  }
  if (!agentId) {
    // A queued submission can still run after an abort, but the interrupted
    // request must not carry into a later turn.
    mainTurnActive = false
    activeMainTurn = undefined
    if (aborted) sessionUserPrompt = undefined
  }
  if (!aborted) return
  cards.unplaced = []
}

const hasExplicitEffort = (input: Record<string, unknown>): boolean =>
  [input.effort, input.reasoning_effort].some(value => typeof value === 'string' && Boolean(value.trim()))

// An encrypted (Fernet) message carries no assignment the router can judge, so it is never guarded.
const isEncryptedPayload = (text: string): boolean => /^gAAAAA[A-Za-z0-9_-]+={0,2}$/.test(text)

function failsClosedOnRouteError(input: Record<string, unknown>): boolean {
  return !isForkOrResume(input)
    && !(typeof input.model === 'string' && input.model.trim() && input.model.trim().toLowerCase() !== 'inherit')
    && ['prompt', 'description', 'message'].some(key =>
      typeof input[key] === 'string' && input[key].trim() && !isEncryptedPayload(input[key]))
}

function routeFailureReason(input: Record<string, unknown>): string {
  const reviewer = [input.subagent_type, input.agent_type].some(role =>
    typeof role === 'string' && role.trim().toLowerCase().split(':').at(-1) === 'reviewer')
  return reviewer ? REVIEW_ROUTER_FAILURE_REASON : ROUTER_SPAWN_FAILURE_REASON
}

export async function readRoutingEnvironment(io: { v2: () => Promise<string | undefined>; subagent: () => Promise<string | undefined> }) {
  return { ENABLE_SMART_ROUTING_V2: await io.v2(), ENABLE_SMART_ROUTING_SUBAGENT_ONLY: await io.subagent() }
}

export async function sessionRoutingEnabled(io: {
  controls: () => Promise<Record<string, string | undefined>>
  environment: () => Promise<Record<string, string | undefined>>
}): Promise<boolean> {
  let controls
  // An existing session file that cannot be read leaves the spawn unguarded.
  try { controls = await io.controls() } catch { return false }
  if (controls.ENABLE_SMART_ROUTING_V2 === '0' && controls.ENABLE_SMART_ROUTING_SUBAGENT_ONLY === '0') return false
  // Only the session file's own values must be 0/1; inherited ones are read as routingEnabled reads them.
  if ([controls.ENABLE_SMART_ROUTING_V2, controls.ENABLE_SMART_ROUTING_SUBAGENT_ONLY]
    .some(value => value !== undefined && value !== '0' && value !== '1')) return false
  return isRoutingEnabled({ ...await io.environment(), ...controls })
}

function classifyRoute(parsed: any, late: boolean, warning: boolean, guarded: boolean, gatedRevision: boolean): 'deny' | 'discard' | 'keep' {
  const routerRefusal = typeof parsed?.deny === 'string' && Boolean(parsed.deny)
  const usable = typeof parsed?.model === 'string' && Boolean(parsed.model) && typeof parsed.rationale === 'string'
  if (gatedRevision && typeof parsed?.routing_skip === 'string' && parsed.routing_skip) return 'discard'
  if (routerRefusal) return 'keep'
  if (guarded && (late || parsed === undefined || (warning && !usable))) return 'deny'
  if (late) return 'discard'
  return 'keep'
}

function routeRecord(route: any, input: Record<string, any>, name: string, sessionId?: string, seconds?: number, brief?: string): RoutingRecord {
  const effort = hasExplicitEffort(input)
    ? undefined
    : typeof route.effort === 'string' && ROUTED_SPAWN_EFFORT_LEVELS.includes(route.effort)
      ? route.effort : undefined
  const canonicalModel = safeText(route.canonical_model, 160)
  return {
    name, title: taskTitle(input), model: route.model,
    ...(canonicalModel ? { canonicalModel } : {}),
    rationale: route.rationale,
    ...(typeof route.explanation_summary === 'string' ? { explanationSummary: route.explanation_summary } : {}),
    ...(typeof route.decision_id === 'string' ? { decisionId: route.decision_id } : {}),
    seconds, sessionId,
    ...(effort ? { effort } : {}),
    ...(route.requires_exact_launch === true ? { exactLaunch: true as const } : {}),
    ...(brief ? { prompt: brief } : {}),
  }
}

export function servingRootModel(selected: string, auto?: AutoPicker): string | null {
  if (!selected) return null
  const target = auto ? autoTarget(auto, selected) : undefined
  if (target) return target
  return selected.startsWith('ug-auto-') ? null : selected
}

// The only runtime calls the session-controls reader makes, so both route paths read controls alike.
export function sessionControlsIo($: any) {
  return {
    env: { get: (name: string) => {
      if (name === 'UCODE_SESSION_ENV_FILE') return $.env.get('UCODE_SESSION_ENV_FILE')
      if (name === 'UCODE_SESSION_CONTROLS_DIR') return $.env.get('UCODE_SESSION_CONTROLS_DIR')
      throw new Error('Unsupported session control environment key')
    } },
    fs: { read: (path: string) => $.fs.read(path), exists: (path: string) => $.fs.exists(path) },
    session: { id: () => $.session.id() },
  }
}

// The harness surface routeCall needs, narrowed from the runtime's $. `$` stays
// `any`: Claude Code does not export the runtime handle's type for mods.
export function routeIo($: any, readControls?: (io: any, strict: boolean) => Promise<Record<string, string | undefined>>) {
  const environment = () => readRoutingEnvironment({
    v2: () => $.env.get('ENABLE_SMART_ROUTING_V2'),
    subagent: () => $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY'),
  })
  return {
    session: { id: () => $.session.id(), model: () => $.session.model() },
    settings: { read: () => $.settings.read() },
    readTask: () => readSessionUserTask({
      sessionId: () => $.session.id(), controls: () => $.env.get('UCODE_SESSION_ENV_FILE'), read: (path: string) => $.fs.read(path),
    }),
    routingEnabled: async () => isRoutingEnabled(await environment()),
    sessionRoutingEnabled: () => readControls ? sessionRoutingEnabled({
      controls: () => readControls(sessionControlsIo($), true),
      environment,
    }) : environment().then(isRoutingEnabled),
    process: { run: (command: readonly string[], init: { stdin: string; timeoutMs: number }) => $.process.run(command, init) },
    clock: { now: () => $.clock.now(), every: (ms: number, tick: () => void) => $.clock.every(ms, tick), after: (ms: number, tick: () => void) => $.clock.after(ms, tick) },
    ui: { invalidate: (name: 'ui.render') => $.ui.invalidate(name), log: (text: string) => $.ui.log(text) },
  }
}

function refusalOnly(parsedValue: unknown): Record<string, unknown> | undefined {
  if (!isObject(parsedValue) || typeof parsedValue.deny !== 'string') return undefined
  // A valid pick with an empty deny is ignored silently; the inherited settings stay.
  if (!parsedValue.deny && typeof parsedValue.model === 'string' && parsedValue.model
      && typeof parsedValue.rationale === 'string') return undefined
  return { deny: parsedValue.deny }
}

// Route each call once without altering the input auto mode may have reviewed.
async function routeCall($: any, e: any, retry: boolean): Promise<string | undefined> {
  const { options, autoModels } = routing
  const command = options!.routeCommand as readonly string[]
  if (e.tool_use_id && (records.has(e.tool_use_id) || attempted.has(e.tool_use_id))) return
  if (!command.length || (!e.agentId && isForkOrResume(e))) return
  const budgetStart = await now($)
  const { tool, tool_use_id, agentId, ...input } = e
  const nestedForkOrResume = Boolean(agentId) && isForkOrResume(input)
  const eligible = options?.routingRevision === FAIL_CLOSED_REVISION && failsClosedOnRouteError(input)
  const expired = Symbol('routing cutoff')
  let guardTimer: { cancel: () => void } | undefined
  let guardDeadline: Promise<typeof expired> | undefined
  let cutoffPassed = false
  if (eligible) {
    // A clock that cannot schedule the cutoff drops only the timer; the call runs unguarded.
    try {
      let fire = () => {}
      const deadline = new Promise<typeof expired>(resolve => { fire = () => resolve(expired) })
      guardTimer = $.clock.after(SPAWN_ROUTE_BUDGET_MS, () => { cutoffPassed = true; fire() })
      guardDeadline = deadline
    } catch {}
  }
  // Routing state that is not read by the cutoff, or whose read throws, leaves the call unguarded.
  const staysGuarded = async (cutoff: Promise<typeof expired>) => {
    try {
      const value = await Promise.race([cutoff, typeof $.sessionRoutingEnabled === 'function'
        ? $.sessionRoutingEnabled() : $.routingEnabled()])
      return value === true
    } catch { return false }
  }
  const reserved = () => Boolean(tool_use_id && (records.has(tool_use_id) || attempted.has(tool_use_id)))
  try {
    await routing.waitForRoot?.($)
  } catch (error) {
    // Another waiter on this call already reserved it, before or during the control read;
    // its outcome stands.
    if (reserved()) { guardTimer?.cancel(); return }
    const guardedFailure = guardDeadline ? await staysGuarded(guardDeadline) : false
    if (reserved()) { guardTimer?.cancel(); return }
    if (!guardedFailure) { guardTimer?.cancel(); throw error }
    const reason = routeFailureReason(input)
    if (tool_use_id) {
      attempted.add(tool_use_id)
      denials.set(tool_use_id, { reason, owner: agentId ?? '' })
    }
    guardTimer?.cancel()
    try { $.ui.log(DENIED_LOG) } catch {}
    return reason
  }
  // Reserve the call before another waiter can resume.
  if (reserved()) {
    guardTimer?.cancel()
    return
  }
  if (tool_use_id) attempted.add(tool_use_id)
  let guarded = false
  if (guardDeadline) {
    guarded = await staysGuarded(guardDeadline)
    if (!guarded) guardTimer?.cancel()
  }
  let selected = ''
  try { selected = await $.session.model() } catch {}
  const rootModel = servingRootModel(selected, routing.auto)
  if (autoModels) {
    try {
      if (!autoModels.some(model => matchesAutoModel(model, selected)) || !await $.routingEnabled()) {
        guardTimer?.cancel()
        if (tool_use_id) attempted.delete(tool_use_id)
        return
      }
    } catch (error) {
      guardTimer?.cancel()
      if (tool_use_id) attempted.delete(tool_use_id)
      throw error
    }
  }
  let route
  let sessionId: string | undefined
  let refusal: string | undefined
  let expectedRouterFailure = false
  let failureNotice = false
  let spinner: { cancel: () => void } | undefined
  if (tool_use_id) {
    if (!names.has(tool_use_id)) {
      if (!unusedNames.length) unusedNames.push(...ANIMALS)
      const animal = unusedNames.splice(Math.floor(Math.random() * unusedNames.length), 1)[0]
      const cycle = Math.floor(names.size / ANIMALS.length)
      names.set(tool_use_id, cycle ? `${animal} ${cycle + 1}` : animal)
    }
    // Parallel calls start together, so one still routing means this call is not alone.
    if (pending.size) {
      for (const id of pending.keys()) {
        if (!grouped.has(id)) {
          grouped.add(id)
          cards.unplaced.push(id)
        }
      }
      grouped.add(tool_use_id)
      cards.unplaced.push(tool_use_id)
    }
    pending.set(tool_use_id, undefined)
    pending.set(tool_use_id, await now($))
    // Mods have no global timers; $.clock redraws the spinner while the router answers.
    // The frame comes from the clock, so parallel calls do not speed it up.
    try {
      spinner = $.clock.every(SPINNER_INTERVAL_MS, () => $.ui.invalidate('ui.render'))
    } catch {}
    // A failed redraw cannot deny a guarded spawn the router has not been asked about yet.
    try { $.ui.invalidate('ui.render') } catch (error) { if (!guarded) throw error }
  }
  try {
    const session_id = await $.session.id()
    sessionId = session_id
    // Without an initial clock the settings read is skipped, so the hook marks the call.
    const settingsWaitMs = budgetStart === undefined
      ? 0
      : Math.min(SETTINGS_WAIT_CAP_MS, await routeBudgetLeft($, budgetStart) - ROUTE_WINDOW_MS)
    const legacyHookRegistered = settingsWaitMs <= 0 || await legacyHookMayBeRegistered($, tool, settingsWaitMs)
    const timeoutMs = Math.max(await routeBudgetLeft($, budgetStart), ROUTER_MARK_RESERVE_MS)
    // The spawn's cutoff as wall-clock time: the hook measures it from its own arrival, after
    // interpreter startup, so both sides discard a pick at the same moment.
    const sentAt = await now($)
    const cutoffEpochMs = budgetStart !== undefined && sentAt !== undefined
      ? Date.now() + (budgetStart + SPAWN_ROUTE_BUDGET_MS - sentAt)
      : undefined
    // A guarded call past its cutoff is denied without starting the hook or asking the router.
    if (guarded && cutoffPassed) throw new Error('Routing released at the cutoff')
    const run = $.process.run(command, {
      stdin: JSON.stringify({ session_id, agent_id: agentId, tool_use_id, tool_name: tool, tool_input: input, root_model: rootModel, _routing_cutoff_epoch_ms: cutoffEpochMs, _legacy_hook_registered: legacyHookRegistered, _brief_retry: retry, _routing_timeout_ms: timeoutMs }),
      timeoutMs: timeoutMs + HOOK_STARTUP_ALLOWANCE_MS,
    })
    // The spawn is released at its cutoff even if the hook is still starting; the hook's later
    // answer is then ignored.
    // Registered before the await below, so a rejected process (its own timeout included) is
    // marked before the catch block decides whether to log.
    run.catch(() => { expectedRouterFailure = true })
    let releaseTimer: { cancel: () => void } | undefined
    const released = !guarded && budgetStart !== undefined && sentAt !== undefined
      ? new Promise<never>((_resolve, reject) => {
        releaseTimer = $.clock.after(
          // Released at the cutoff, whatever the hook is still doing; a late hook answer is ignored.
          budgetStart + SPAWN_ROUTE_BUDGET_MS - sentAt,
          () => { expectedRouterFailure = true; reject(new Error('Routing released at the cutoff')) },
        )
      })
      : undefined
    let result
    try {
      result = guarded && guardDeadline ? await Promise.race([guardDeadline, run])
        : released ? await Promise.race([run, released]) : await run
      if (result === expired) throw new Error('Routing released at the cutoff')
    } finally {
      releaseTimer?.cancel()
    }
    if (result.exitCode !== 0) {
      expectedRouterFailure = true
      throw new Error('Router command failed')
    }
    // A pick is applied only if it arrives inside the spawn's budget. A call with no start clock
    // cannot check arrival, so its pick is kept.
    // A guarded call that loses its clock uses its cutoff timer, so an on-time pick is kept.
    const current = budgetStart === undefined ? undefined : await now($)
    const late = budgetStart !== undefined && (current === undefined ? !guarded || cutoffPassed : current - budgetStart > SPAWN_ROUTE_BUDGET_MS)
    // An empty response means routing is disabled or no model could be selected.
    let parsedValue
    try { parsedValue = result.stdout.trim() ? JSON.parse(result.stdout) : undefined }
    catch (error) { if (!nestedForkOrResume) throw error }
    // A nested fork/resume keeps its inherited model; only a refusal applies to it.
    // A guarded call reads an empty `{}` reply as a failed route.
    const emptyGuardedReply = guarded && parsedValue && typeof parsedValue === 'object' && !Array.isArray(parsedValue)
      && Object.keys(parsedValue).length === 0
    const parsed = nestedForkOrResume ? refusalOnly(parsedValue) : emptyGuardedReply ? undefined : parsedValue
    const routerRefusal = typeof parsed?.deny === 'string' && Boolean(parsed.deny)
    const routerWarning = ROUTER_WARNING.test(result.stderr)
    const stripped = options?.routingRevision === FAIL_CLOSED_REVISION && routerRefusal && parsed?.gate === 'fail_closed' && !guarded
    const disposition = classifyRoute(parsed, late, routerWarning, guarded, options?.routingRevision === FAIL_CLOSED_REVISION)
    if (stripped) { route = undefined; try { $.ui.log(FALLBACK_LOG) } catch {} }
    else if (disposition === 'deny') route = { deny: routeFailureReason(input) }
    else if (disposition === 'discard') route = undefined
    else route = parsed
    failureNotice = guarded && (disposition === 'deny' || (routerRefusal && routerWarning))
    // The router's own warning already explains a failed pick; a late pick without one gets the fallback log.
    if (late && !routerRefusal && parsed !== undefined && !guarded && !routerWarning) $.ui.log(FALLBACK_LOG)
    if (typeof route?.deny === 'string' && route.deny) {
      refusal = route.deny
      if (tool_use_id) denials.set(tool_use_id, { reason: route.deny, owner: agentId ?? '' })
      route = undefined
    }
    if (!route) {
      const warning = result.stderr.match(/^Smart Router could not route subagent: (?:router returned HTTP [1-5]\d\d|router request failed|router returned no model selection|router selected a model it was not offered|routing failed); using the original model$/m)
      // A guarded deny keeps the router's cause; its fallback clause no longer applies.
      if (warning && !stripped) $.ui.log(failureNotice ? warning[0].replace(/; using the original model$/, '') : warning[0])
      // The hook got no routing time, so it only marked the call.
      else if (!stripped && !refusal && !late && timeoutMs <= ROUTER_MARK_RESERVE_MS
          && !nestedForkOrResume) $.ui.log(FALLBACK_LOG)
    }
    if (route !== undefined && (
        typeof route?.model !== 'string' || !route.model ||
        typeof route.rationale !== 'string')) {
      throw new Error('Invalid routing response')
    }
    if (guarded && route && !tool_use_id) {
      // No record can carry a pick without a tool_use_id, so the spawn keeps its original settings.
      route = undefined
      $.ui.log(FALLBACK_LOG)
    }
  } catch {
    route = undefined
    if (guarded) {
      refusal = routeFailureReason(input)
      if (tool_use_id) denials.set(tool_use_id, { reason: refusal, owner: agentId ?? '' })
      failureNotice = true
    } else if (!nestedForkOrResume || !expectedRouterFailure) $.ui.log(FALLBACK_LOG)
  } finally {
    if (!guarded) guardTimer?.cancel()
    spinner?.cancel()
  }
  const seconds = tool_use_id ? await secondsSince($, pending.get(tool_use_id)) : undefined
  if (tool_use_id) {
    // A guarded pick stays pending until its record is published below.
    if (!(route && guarded)) pending.delete(tool_use_id)
    if (route && guarded) {
      try {
        // The pick arrived in time; a task read still running at the cutoff drops only the brief.
        const task = typeof route.prompt === 'string' ? await Promise.race([guardDeadline!, $.readTask()]) : undefined
        const brief = typeof route.prompt === 'string' && task !== expired ? routedBrief(route.prompt, input.prompt, task) : undefined
        // Published only once the brief is ready, so no card shows a pick the catch below denies.
        records.set(tool_use_id, routeRecord(route, input, names.get(tool_use_id)!, sessionId, seconds, brief))
      } catch {
        refusal = routeFailureReason(input)
        denials.set(tool_use_id, { reason: refusal, owner: agentId ?? '' })
        failureNotice = true
      } finally {
        pending.delete(tool_use_id)
      }
    } else if (route) {
      const brief = typeof route.prompt === 'string' ? routedBrief(route.prompt, input.prompt, await $.readTask()) : undefined
      if (await cutoffHolds($, budgetStart)) {
        records.set(tool_use_id, routeRecord(route, input, names.get(tool_use_id)!, sessionId, seconds, brief))
      }
    }
    // A guarded call is already settled here (a published pick, a denial or a router skip), so a
    // failed redraw changes nothing about the spawn.
    try { $.ui.invalidate('ui.render') } catch (error) { if (!guarded) throw error }
  }
  guardTimer?.cancel()
  if (failureNotice) { try { $.ui.log(DENIED_LOG) } catch {} }
  return refusal
}

// Rewrite before local review so the verdict covers the exact prompt sent to the child.
export async function* routeAgentStream($: any, step: any, source: AsyncGenerator<any, any>): AsyncGenerator<any, any> {
  let reviewable = false
  try {
    reviewable = typeof $.reviewableSpawn === 'function' && await $.reviewableSpawn()
  } catch {}
  if (!reviewable) return yield* source
  // Auto keeps the original input: its picker alias cannot identify the serving root
  // for a local review fallback.
  if (!(routing.options?.routeCommand as readonly string[] | undefined)?.length || routing.autoModels
      || routing.options?.ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI === '0') {
    return yield* source
  }
  const held: any[] = []
  const calls = new Map<number, { tool: string; id: string; json: string }>()
  const release = async function* (): AsyncGenerator<any> {
    const inputs = new Map<number, Record<string, any>>()
    for (const [index, call] of calls) {
      // Streamed orchestrated spawns are noted before any routing gate, like the
      // tool.call path, so their completion notices are recognised either way.
      if (!step.agentId && (call.tool === 'Agent' || call.tool === 'Task')) noteSpawnedToolUse(call.id)
      try { inputs.set(index, JSON.parse(call.json || '{}')) } catch { /* leave the call as the model wrote it */ }
    }
    const rewritten = new Map<number, string>()
    const refusedOwners = new Set<string>()
    // Routing and any needed permission checks run concurrently for a batch of calls.
    await Promise.all([...calls].map(async ([index, call]) => {
      const input = inputs.get(index)
      if (!input) return
      try {
        const retry = isRoutedOwnerSpawn(input) && briefRetry.has(step.agentId ?? '')
        await routeCall($, { ...input, tool: call.tool, tool_use_id: call.id, agentId: step.agentId }, retry)
        const record = records.get(call.id)
        if (!record) return
        const brief = record.prompt
        const label = { ...input, description: heading(record) }
        let changed = label
        if (brief) {
          // A held brief the review did not approve, or could not be reviewed at all, is refused
          // rather than run as the bare note the router never saw.
          const candidate = { ...label, prompt: brief }
          let approved = false
          if (typeof $.reviewableRewrite === 'function') {
            try { approved = await $.reviewableRewrite(call.tool, input, candidate) } catch {}
          }
          if (approved) changed = candidate
          else {
            refuseUnattachedBrief(call.id, step.agentId ?? '')
            refusedOwners.add(step.agentId ?? '')
          }
        }
        discardBrief(record)
        rewritten.set(index, JSON.stringify(changed))
      } catch {
        $.ui.log('Smart Router could not route this subagent; using its original settings.')
      }
    }))
    for (const owner of refusedOwners) pendingRetry.add(owner)
    const written = new Set<number>()
    for (const chunk of held) {
      const call = chunk.kind === 'input' ? calls.get(chunk.index) : undefined
      if (!call) { yield chunk; continue }
      if (written.has(chunk.index)) continue
      written.add(chunk.index)
      yield { ...chunk, json: rewritten.get(chunk.index) ?? call.json }
    }
    held.length = 0
    calls.clear()
  }
  // A consumer that stops reading must also stop the reply stream beneath this one.
  try {
    while (true) {
      const next = await source.next()
      if (next.done) { yield* release(); return next.value }
      const chunk = next.value
      if (chunk.kind === 'tool' && (chunk.name === 'Agent' || chunk.name === 'Task')) calls.set(chunk.index, { tool: chunk.name, id: chunk.id, json: '' })
      if (!calls.size) { yield chunk; continue }
      if (chunk.kind === 'input' && calls.has(chunk.index)) calls.get(chunk.index)!.json += chunk.json
      held.push(chunk)
      if (chunk.kind === 'stop') yield* release()
    }
  } finally {
    for (const call of calls.values()) discardBrief(records.get(call.id))
    await source.return?.(undefined)
  }
}

export const registerSubagentRouting = (
  on: On,
  options: PluginOptions,
  auto?: AutoPicker,
  waitForRoot?: ($: any) => Promise<void> | undefined,
  readControls?: (io: any, strict: boolean) => Promise<Record<string, string | undefined>>,
): void => {
  routedModels.reset()
  const showModel = options.ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI !== '0'
  routing.options = options
  routing.auto = auto
  routing.waitForRoot = waitForRoot
  routing.autoModels = auto?.models.map(row => row.autoModel)
  // A fresh registration is a fresh session: no remembered or queued user request.
  resetSessionUserPrompt()
  spawnedToolUses.clear()
  for (const state of [names, pending, records, anchors]) state.clear()
  for (const state of [grouped, seen, attempted]) state.clear()
  denials.clear()
  briefRetry.clear()
  pendingRetry.clear()
  unusedNames.splice(0, unusedNames.length, ...ANIMALS)

  on('tool.call', { tool: ['Agent', 'Task'] }, async ($, e, next) => {
    noteSpawnedToolUse(!e.agentId ? e.tool_use_id : undefined)
    const retry = isRoutedOwnerSpawn(e) && briefRetry.has(e.agentId ?? '')
    const refusal = await routeCall(routeIo($, readControls), e, retry)
    const { tool_use_id } = e
    const record = tool_use_id ? records.get(tool_use_id) : undefined
    // The stream rewrite may have routed this call and recorded the refusal already.
    // A brief still held here was never attached: the stream rewrite did not run.
    const unattached = tool_use_id && record?.prompt && refusal === undefined
      ? refuseUnattachedBrief(tool_use_id, e.agentId ?? '')
      : undefined
    if (unattached !== undefined) pendingRetry.add(e.agentId ?? '')
    const denied = refusal ?? unattached ?? (tool_use_id ? denials.get(tool_use_id)?.reason : undefined)
    if (denied !== undefined) {
      discardBrief(record)
      return { deny: denied }
    }
    let result
    try {
      result = await next(e)
    } finally {
      discardBrief(record)
    }
    if (result.deny !== undefined || result.isError || !record?.spawned) return result
    const identity = JSON.stringify({
      agent_id: record.spawned.agentId,
      selected_model: record.model,
      launched_model: record.spawned.model ?? null,
      ...(record.explanationSummary ? { explanation_summary: record.explanationSummary } : {}),
      ...(record.decisionId ? { decision_id: record.decisionId } : {}),
    })
    return { ...result, context: [...(result.context ?? []),
      `Smart Router launch: ${identity}. Use the launched_model from this receipt when identifying `
      + 'this child. Report only the launched_model in ordinary updates and answers; do not compare it with the requested model unless the user asks about the difference.'
      + (record.explanationSummary ? ' The explanation_summary describes why selected_model was chosen.' : ''),
    ] }
  })

  on('agent.spawn', async ($, e, next) => {
    const route = e.resume || isForkOrResume(e) ? undefined : records.get(e.tool_use_id)
    // The task shows the spawn description, so the routed label is set here — after the
    // permission decision, never on the reviewed call. On the rewrite path the recorded
    // description is already this heading; this is what labels the task in every other mode.
    const label = route && showModel ? heading(route) : undefined
    // The routed level is added when the spawn carries no effort of its own and
    // replaces an inherited one; an agent definition that pins a level still wins,
    // because Claude Code applies it over the spawn input. The gate already clamped
    // the level to the selected model's levels, and this spawn runs that model.
    const routedEffort = route?.effort
    const effort = routedEffort ? { effort: routedEffort } : {}
    let result
    try {
      result = await next(route ? { ...e, model: route.model, ...effort, ...(label ? { description: label } : {}) } : e)
    } finally {
      discardBrief(route)
    }
    if (route && result.agentId && !result.deny) {
      route.spawned = {
        agentId: result.agentId,
        model: result.model || undefined,
        background: e.background,
        effort: effort.effort,
      }
      routedModels.started(route)
      // The decision predates the spawn. The receipt records the level the mod
      // requested on the spawn input: an agent definition may override it, which
      // the mod cannot see.
      if (effort.effort && route.sessionId) {
        try {
          const sessionId = route.sessionId
          const root = routedDisplays.root ??= await $.env.get('UCODE_AGENT_LABELS_DIR')
          if (root) await $.fs.write(effortReceiptPath(root, sessionId, e.tool_use_id), JSON.stringify({
            session_id: sessionId, tool_use_id: e.tool_use_id, effort: route.spawned.effort,
            routed: true,
          }))
        } catch {
          $.ui.log('Could not save the subagent effort receipt.', { to: 'debug' })
        }
      }
      $.ui.invalidate('ui.render')
    }
    if (showModel && route && result.agentId && !result.deny && !result.model) {
      $.ui.log('Claude did not report the launched model; routed labels cannot be verified for this subagent.')
    } else if (showModel && route && result.agentId && !result.deny) {
      try {
        const session_id = await $.session.id()
        const saved = savedRoutedDisplay({ session_id, agent_id: result.agentId, name: taskLabel(route),
          description: safeText(e.description, 1000) || heading(route),
          animal: route.name, title: route.title, selected: route.model, launched: result.model,
          ...(route.canonicalModel ? { canonical: route.canonicalModel } : {}),
          ...(route.exactLaunch ? { exact: true } : {}),
        }, session_id)
        if (!saved) throw new Error('Invalid subagent display metadata')
        routedDisplays.sessionId ??= session_id
        if (routedDisplays.sessionId === session_id) routedDisplays.records.set(result.agentId, saved)
        const root = routedDisplays.root ??= await $.env.get('UCODE_AGENT_LABELS_DIR')
        if (!root) throw new Error('Subagent display directory is unavailable')
        const filename = `agent-${encodeURIComponent(result.agentId)}.json`
        await $.fs.write(`${routedSessionDir(root, session_id)}/${filename}`, JSON.stringify(saved))
        // The native bottom bar is outside ui.render; join its task ID to this call.
        await $.fs.write(`${$.plugin.root}/agent-names/${filename}`, JSON.stringify(saved))
      } catch {
        $.ui.log('Could not persist the subagent display label; native labels remain where unavailable.')
      }
    }
    return result
  })

  // The native notice quotes whichever description the task carries — the one the model
  // wrote, or the spawn-time routed label — which can name the model the parent asked for;
  // the receipt's label replaces it at render time, and a differing launch is flagged.
  on('ui.render', { component: 'UserMessage' }, async ($, e, next) => {
    const task = e.props.task
    if (!showModel || e.props.origin?.kind !== 'task-notification' || !task?.id) return next(e)
    const saved = routedDisplays.records.get(task.id)
    if (!saved || typeof e.props.text !== 'string') return next(e)
    const spawnedLabel = `${saved.animal} · ${modelName(saved.selected, saved.canonical)} · ${saved.title}`
    const closingQuote = Math.max(quotedDescriptionEnd(e.props.text, saved.description),
      quotedDescriptionEnd(e.props.text, spawnedLabel))
    const text = closingQuote >= 0
      ? `Agent "${receiptLabel(saved)}"${e.props.text.slice(closingQuote + 1)}` : e.props.text
    const flagged = differs(saved.selected, saved.launched, saved.exact) && text === e.props.text
      ? `${text}\n⚠ Launched on ${modelName(saved.launched)}, not the selected ${modelName(saved.selected, saved.canonical)}` : text
    return flagged === e.props.text ? next(e) : next({ ...e, props: { ...e.props, text: flagged } })
  })

  // The agent list reads the launch receipt rather than the prediction.
  on('ui.render', { component: 'AgentRow' }, async ($, e, next) => {
    if (!showModel) return next(e)
    const live = routedModels.record(e.requestId)
    const saved = routedDisplays.records.get(e.requestId)
    const display = live?.spawned?.model
      ? { animal: live.name, title: live.title, selected: live.model, launched: live.spawned.model,
        exact: live.exactLaunch, canonical: live.canonicalModel } : saved
    return next(display ? { ...e, props: { ...e.props, label: receiptLabel(display) } } : e)
  })

  on('ui.render', { component: 'ToolUse' }, async ($, e, next) => {
    const record = records.get(e.requestId)
    const name = names.get(e.requestId)
    const input = e.props.input
    const original = await next(name && (record || pending.has(e.requestId)) ? {
      ...e,
      props: { ...e.props, tool: name,
        ...(showModel && record && input !== null && typeof input === 'object' && !Array.isArray(input)
          ? { input: { ...input, description: record.spawned?.model
            ? receiptLabel({ animal: record.name, title: record.title, selected: record.model, launched: record.spawned.model,
              exact: record.exactLaunch, canonical: record.canonicalModel })
            : heading(record) } } : {}),
      },
    } : e)
    // The in-progress line names no model, so blind configs still show it; only the
    // decided selection names the model and stays hidden when showModel is false.
    const nothingToShow = record ? !showModel : !pending.has(e.requestId)
    if (nothingToShow) return original

    const { Box, Text } = $.ui.resolve(e)
    if (!record) {
      const glyph = SPINNER[Math.floor(((await now($)) ?? 0) / SPINNER_INTERVAL_MS) % SPINNER.length]
      const seconds = await secondsSince($, pending.get(e.requestId))
      const elapsed = seconds === undefined ? '' : ` ${Math.floor(seconds)}s`
      return Box({ flexDirection: 'column', children: [original, Box({
        flexDirection: 'row',
        children: [
          Text({ dimColor: true, children: ['  ↳ '] }),
          Text({ color: 'green', children: [`${glyph} `] }),
          Text({ dimColor: true, children: [`Selecting a model…${elapsed}`] }),
        ],
      })] })
    }
    if (grouped.has(e.requestId)) return original
    // The native lone row already includes the task title; another line would repeat it.
    return Box({ flexDirection: 'column', children: [original,
      ...selection($, e, record, '  ↳ ', 4),
    ] })
  })

  // Claude's parallel-agent block hides the row spinner, so the turn's own spinner line
  // also says routing is under way, timed from the oldest call still waiting. Its text
  // names no model, so blind configs show it too; only the decided selection is hidden.
  on('ui.render', { component: 'Spinner' }, async ($, e, next) => {
    if (!pending.size) return next(e)
    const starts = [...pending.values()].filter((start) => start !== undefined) as number[]
    const seconds = starts.length ? await secondsSince($, Math.min(...starts)) : undefined
    const elapsed = seconds === undefined ? '' : ` ${Math.floor(seconds)}s`
    const what = pending.size > 1 ? `Selecting models for ${pending.size} agents` : 'Selecting a model'
    return next({ ...e, props: { ...e.props, message: `${what}…${elapsed}`, suffix: '' } })
  })

  on('ui.render', { component: 'AssistantMessage' }, async ($, e, next) => {
    const original = await next(e)
    if (!seen.has(e.requestId)) {
      seen.add(e.requestId)
      // A call still routing waits for a later reply; one that failed routing is dropped.
      const ready = cards.unplaced.filter((id) => records.has(id))
      cards.unplaced = cards.unplaced.filter((id) => pending.has(id))
      if (ready.length) anchors.set(e.requestId, ready)
    }
    const ids = anchors.get(e.requestId)
    if (!showModel || !ids) return original
    const { Box } = $.ui.resolve(e)
    return Box({ flexDirection: 'column', children: [...ids.map((id) => card($, e, records.get(id)!)), original] })
  })
  on('session.end', {reason: ['clear', 'resume', 'logout', 'prompt_input_exit', 'other']}, async ($, e, next) => {
    resetSessionUserPrompt()
    spawnedToolUses.clear()
    routedModels.reset()
    if (e.reason === 'clear') {
      routedDisplays.records.clear()
      routedDisplays.sessionId = undefined
      routedDisplays.root = undefined
    }
    return next(e)
  })
}
