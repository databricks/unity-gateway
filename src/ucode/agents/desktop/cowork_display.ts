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
async function hook($: any, payload: Record<string, any>, timeoutMs = 60000) {
  const config = JSON.parse(await $.fs.read(`${$.plugin.root}/hooks/cowork-display.json`));
  return $.process.run([...config.routeCommand, '--config', `${$.plugin.root}/cowork-routing.json`], {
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

  on('session.start', async ($, event, next) => {
    try {
      await $.command.register({name: 'smart-router', description: 'Control Smart Router or inspect this task’s routing log', immediate: true});
    } catch {}
    try { await controls($, state, applied); } catch {}
    return next(event);
  });

  on('command.run', {command: ['smart-router', 'ug:smart-router']}, async ($, event) => {
    const action = event.args.trim();
    const query = action.match(/^logs(?:\s+--id\s+([0-9a-f]{4,32}))?$/);
    if (query) {
      try { return await logs($, query[1]); }
      catch { return {text: 'Could not read this task’s routing log. Retry the command.'}; }
    }
    if (!['on', 'off', 'status'].includes(action)) return {text: 'Usage: /smart-router on|off|status|logs [--id <ID>]'};
    try { return {text: (await controls($, state, applied, action)).text}; }
    catch { return {text: 'Could not update Smart Router. Retry the command.'}; }
  });

  on('turn.step', async function* ($, event, next) {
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
        if (item.done) { yield* release(); return item.value; }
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
    const result = await next(decision ? {...event, model: decision.model} : event);
    if (decision) {
      applied.add(event.tool_use_id);
      launches.set(event.tool_use_id, result);
    }
    return result;
  });

  on('turn.complete', ($, event, next) => {
    if (event.isAborted) {
      for (const id of decisions.keys()) if (!applied.has(id)) decisions.delete(id);
    }
    return next(event);
  });
}
