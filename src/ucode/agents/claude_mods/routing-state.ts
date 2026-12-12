import { SMART_ROUTING_KEY, SUBAGENT_ONLY_KEY } from './constants.ts';

export function isRoutingEnabled(environment: Readonly<Record<string, unknown>>): boolean {
  return environment[SMART_ROUTING_KEY] === '1' || environment[SUBAGENT_ONLY_KEY] === '1';
}

export function isOrchestratorEnabled(environment: Readonly<Record<string, unknown>>): boolean {
  return isRoutingEnabled(environment) && environment.ENABLE_SMART_ROUTER_ORCHESTRATOR === '1';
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
