import type { AgentInfo, On, PluginOptions } from 'claude-code'
import { autoTarget, type AutoPicker } from './auto-model.ts'
import {
  LOGS_DETAILS_HINT, SMART_ROUTING_KEY, SUBAGENT_ONLY_KEY, UNSUPPORTED_MODEL_LIST_WARNING, UNSUPPORTED_ROUTER_STATE,
  VALIDATION_FAILED_WARNING,
} from './constants.ts'
import { isRoutingEnabled } from './routing-state.ts'
import { AGENT_TREE_PANE, resetAgentTreeView } from './agent-tree.ts'
import { agentTree } from './agent-tree-state.ts'
import { routedModels, safeText, shortModel } from './subagent-routing.ts'

const BANNER = 'unity gateway smart router'

// The band shows once the route validation finishes and after each toggle, and hides once the
// next prompt's turn completes. A prompt submitted while it shows arms the hide for that turn.
const band = { isVisible: true, isHideArmed: false, isUnsupported: false, isValidationFailed: false }
let validationWatchStarted = false
// Claude draws before session.start, so the band starts held until the route validation settles;
// an unsupported model list turns routing off and must never flash ON.
const validation = { isPending: true, isModelListUnsupported: false }

export function skipStartupValidation(): void {
  validationWatchStarted = true
  validation.isPending = false
}

export function showStatusBand(): void {
  band.isVisible = true
  band.isHideArmed = false
  band.isUnsupported = false
  band.isValidationFailed = false
}

export function startStatusBandTurn(): void {
  if (band.isVisible) band.isHideArmed = true
}

// Hides the band at the end of an armed turn; true when the band changed and needs a redraw.
// The register module owns the one turn.complete handler, which the routing cards share.
export function endStatusBandTurn(): boolean {
  // A turn that ends while the route validation is pending keeps the hide armed for the next turn.
  if (!band.isHideArmed || validation.isPending) return false
  band.isVisible = false
  band.isHideArmed = false
  return true
}

type RoutingState = { enabled: boolean; firstPrompt: boolean }

// Claude's capability scanner requires literal names in $.env.get calls.
async function readRoutingState($: any): Promise<RoutingState> {
  let full: unknown
  let subagentOnly: unknown
  let file: unknown
  try {
    full = await $.env.get('ENABLE_SMART_ROUTING_V2')
  } catch {}
  try {
    subagentOnly = await $.env.get('ENABLE_SMART_ROUTING_SUBAGENT_ONLY')
  } catch {}
  try {
    file = await $.env.get('UCODE_SESSION_ENV_FILE')
  } catch {}
  if (typeof file === 'string' && file) {
    try {
      const overrides = JSON.parse(await $.fs.read(file))
      if (overrides && typeof overrides === 'object') {
        if (SMART_ROUTING_KEY in overrides) full = overrides[SMART_ROUTING_KEY]
        if (SUBAGENT_ONLY_KEY in overrides) subagentOnly = overrides[SUBAGENT_ONLY_KEY]
      }
    } catch {}
  }
  return {
    enabled: isRoutingEnabled({ [SMART_ROUTING_KEY]: full, [SUBAGENT_ONLY_KEY]: subagentOnly }),
    firstPrompt: full === '1' && subagentOnly !== '1',
  }
}

export function startStartupValidation(): boolean {
  if (validationWatchStarted) return false
  validationWatchStarted = true
  return true
}

export function settleStartupValidation(): void {
  validation.isPending = false
}

// Holds the band while an Auto pick reruns the route validation.
export function holdStatusBand(): void {
  validation.isPending = true
}

// The hint row is one line, so helper entries share a fixed character budget and the rest
// collapse to "+N more". At least one entry always shows.
const HELPER_BUDGET = 90
const HELPER_NAME_LIMIT = 24

// Whole 5 s steps under a minute, then minutes, then hours: the row redraws only when text changes.
export function formatElapsed(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds))
  if (s < 60) return `${s - (s % 5)}s`
  if (s < 3600) return `${Math.floor(s / 60)}m`
  return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`
}

export type HelperRow = { name: string; model?: string; seconds?: number }

export function helperSummary(rows: readonly HelperRow[], budget = HELPER_BUDGET): string {
  const entries = rows.map(({ name, model, seconds }) =>
    [name.slice(0, HELPER_NAME_LIMIT), model, seconds === undefined ? undefined : formatElapsed(seconds)]
      .filter(Boolean).join(' '))
  let shown = 0
  let length = 0
  for (const entry of entries) {
    const next = length + entry.length + (shown ? 2 : 0)
    if (shown && next > budget) break
    length = next
    shown++
  }
  const more = entries.length - shown
  return entries.slice(0, shown).join(', ') + (more ? `, +${more} more` : '')
}

// When each running helper was first seen: Claude's agent list has no start time.
const firstSeen = new Map<string, number>()

// Auto can never route an unsupported model list, so its OFF band drops the reenable hint.
export function markModelListUnsupported(): void {
  validation.isModelListUnsupported = true
}

export function warnUnsupportedModelList(): void {
  band.isUnsupported = true
}

export function warnValidationFailed(): void {
  band.isValidationFailed = true
}

function routingWarning(): string | undefined {
  if (band.isValidationFailed) return VALIDATION_FAILED_WARNING
  return band.isUnsupported ? UNSUPPORTED_MODEL_LIST_WARNING : undefined
}

// The text after the hint's state: the count, then each running helper. Empty with none running.
async function describeRunning($: any, showModel: boolean): Promise<string> {
  const running: AgentInfo[] = (await $.agent.list()).filter((agent: AgentInfo) => agent.status === 'running')
  for (const id of [...firstSeen.keys()]) if (!running.some((agent) => agent.id === id)) firstSeen.delete(id)
  if (!running.length) return ''
  let now: number | undefined
  try {
    now = await $.clock.now()
  } catch {}
  const rows = running.map((agent): HelperRow => {
    if (now !== undefined && !firstSeen.has(agent.id)) firstSeen.set(agent.id, now)
    const record = routedModels.record(agent.id)
    const started = firstSeen.get(agent.id)
    return {
      // A description is model-written, so it may carry newlines or ANSI codes into a
      // one-line row; safeText strips those, and a blank one falls back to a bare label.
      name: record?.name ?? safeText(agent.description, HELPER_NAME_LIMIT) ?? 'helper',
      // The receipt's model, not the routing accessor: that one keeps the selected model for
      // child inference when the launch differs, and this row reports what actually runs.
      model: showModel && record?.spawned?.model ? shortModel(record.spawned.model) : undefined,
      seconds: now !== undefined && started !== undefined ? (now - started) / 1000 : undefined,
    }
  })
  return ` · ${running.length} subagent${running.length === 1 ? '' : 's'} running: ${helperSummary(rows)}`
}

export const registerStatusBand = (on: On, auto?: AutoPicker, options?: PluginOptions): void => {
  // Same reading as the routing cards: only an explicit 0 hides the model from the main TUI.
  const showModel = options?.ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI !== '0'
  let shown = ''
  let refresh: { cancel: () => void } | undefined
  // A fresh registration starts the elapsed timers over, the way routedModels resets records.
  firstSeen.clear()

  // The prompt hint row always carries the state as a plain tail, so it stays visible after
  // the band hides and flips as soon as a toggle succeeds.
  on('ui.render', { component: 'PromptHint' }, async ($, e, next) => {
    const { enabled } = await readRoutingState($)
    const agents = (shown = await describeRunning($, showModel))
    // Background agents can change state without changing Claude's cached hint props.
    if (!refresh) refresh = $.clock.every(1000, async () => {
      if (await describeRunning($, showModel) !== shown) $.ui.invalidate('ui.render')
    })
    const warning = routingWarning()
    const routerState = enabled ? 'ON' : warning ? UNSUPPORTED_ROUTER_STATE : 'OFF'
    let state = validation.isPending ? '' : `smart router ${routerState}${agents}`
    if (auto && state) {
      // The static Auto row is the default variant's alias; name the session's main model.
      const target = autoTarget(auto, await $.session.model())
      const main = target === undefined ? undefined : auto.models.find((row) => row.model === target)
      if (main) state = `Auto (${main.label}) · ${state}`
    }
    const tail = state && e.props.tail ? `${e.props.tail} · ${state}` : state || e.props.tail
    const original = await next({ ...e, props: { ...e.props, tail } })
    if (e.surface === 'mobile' || !((await $.agent.list()).length || agentTree.nodes.size || agentTree.routes.size)) return original
    const { Box, Button } = $.ui.resolve(e)
    return Box({ flexDirection: 'column', children: [original,
      Button({ key: 'view-subagents', label: 'View subagents', plain: true,
        onPress: async () => {
          try {
            // Keep engine calls inline for the native mod compiler.
            resetAgentTreeView()
            const own = (await $.ui.panes()).find(pane => pane.id === AGENT_TREE_PANE.id)
            if (own && !own.isShown) await $.ui.close({id: AGENT_TREE_PANE.id})
            return await $.ui.open(AGENT_TREE_PANE)
          } catch {
            $.ui.log('Could not open the subagent view; retry, or use /smart-router tree.')
            return undefined
          }
        } }),
    ] })
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const theirs = await next(e)
    const isBandShown = band.isVisible && !validation.isPending
    if (!isBandShown) return theirs
    const { Box, Text } = $.ui.resolve(e)
    const { enabled, firstPrompt } = await readRoutingState($)

    const warning = routingWarning()
    const pill = enabled
      ? Text({ bold: true, color: 'black', backgroundColor: 'green', children: [' ON '] })
      : Text({ bold: true, color: 'black', backgroundColor: warning ? 'yellow' : 'gray', children: [' OFF '] })
    const reenable = auto && validation.isModelListUnsupported
      ? undefined
      : Text({ dimColor: true, children: [auto ? "— Reenable with Auto in '/model'" : "— Reenable with '/smart-router on'"] })
    const trailer = warning
      ? Text({ color: 'yellow', children: [`${warning} ${LOGS_DETAILS_HINT}`] })
      : enabled
      ? Text({
          dimColor: true,
          italic: true,
          children: ['— ' + (firstPrompt ? 'routing first prompt + subagents' : 'routing subagents')],
        })
      : reenable

    const line = Box({
      flexDirection: 'row',
      columnGap: 1,
      children: [Text({ bold: true, children: [BANNER] }), pill, ...(trailer ? [trailer] : [])],
    })
    const children = [line]
    if (theirs) children.push(theirs)
    return Box({ flexDirection: 'column', children })
  })
}
