import { SMART_ROUTING_KEY, SUBAGENT_ONLY_KEY } from './constants.ts';

export function isRoutingEnabled(environment: Readonly<Record<string, unknown>>): boolean {
  return environment[SMART_ROUTING_KEY] === '1' || environment[SUBAGENT_ONLY_KEY] === '1';
}

export function isOrchestratorEnabled(environment: Readonly<Record<string, unknown>>): boolean {
  return isRoutingEnabled(environment) && environment.ENABLE_SMART_ROUTER_ORCHESTRATOR === '1';
}

export async function readSessionControls(io: { path: () => Promise<string | undefined>; read: (path: string) => Promise<string> }): Promise<Record<string, string>> {
  const current: Record<string, string> = {};
  const path = await io.path();
  if (path) {
    try {
      const overrides = JSON.parse(await io.read(path));
      for (const key of ['ENABLE_SMART_ROUTING_V2', 'ENABLE_SMART_ROUTING_SUBAGENT_ONLY', 'ENABLE_SMART_ROUTER_ORCHESTRATOR', 'ENABLE_SMART_ROUTING_SAVINGS', 'ENABLE_SMART_ROUTER_AUTO_MODE', 'ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI', 'ENABLE_SMART_ROUTING_EFFORT', 'ROUTER_POLICIES_VERSION']) {
        if (typeof overrides?.[key] === 'string') current[key] = overrides[key];
      }
    } catch {}
  }
  return current;
}

type ReviewGuard = {
  autoMode?: unknown;
  serverReview: unknown;
  nonessentialTraffic: unknown;
  telemetry: unknown;
  doNotTrack: unknown;
};

// The fallback-off flags mirror Claude's CT() local-review gate; server review must also be off.
export function canReviewRewrittenSpawn(guard: ReviewGuard | undefined): boolean {
  if (!guard || !('serverReview' in guard) || !('nonessentialTraffic' in guard)
      || !('telemetry' in guard) || !('doNotTrack' in guard)) return false;
  return guard.autoMode !== '1'
    && guard.serverReview !== '1'
    && !guard.nonessentialTraffic
    && !guard.telemetry
    && !['1', 'true', 'yes', 'on'].includes(`${guard.doNotTrack ?? ''}`.toLowerCase().trim());
}

// Both calls must require the host's permission decider before changing input.
export function hasReviewGate(original: unknown, rewritten: unknown): boolean {
  return original === 'ask' && rewritten === 'ask';
}
