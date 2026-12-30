import { SMART_ROUTING_KEY, SUBAGENT_ONLY_KEY } from './constants.ts';

export function isRoutingEnabled(environment: Readonly<Record<string, unknown>>): boolean {
  return environment[SMART_ROUTING_KEY] === '1' || environment[SUBAGENT_ONLY_KEY] === '1';
}

type ReviewGuard = {
  serverReview: unknown;
  nonessentialTraffic: unknown;
  telemetry: unknown;
  doNotTrack: unknown;
};

// The fallback-off flags mirror Claude's CT() local-review gate; server review must also be off.
export function canReviewRewrittenSpawn(guard: ReviewGuard | undefined): boolean {
  if (!guard || !('serverReview' in guard) || !('nonessentialTraffic' in guard)
      || !('telemetry' in guard) || !('doNotTrack' in guard)) return false;
  return guard.serverReview !== '1'
    && !guard.nonessentialTraffic
    && !guard.telemetry
    && !['1', 'true', 'yes', 'on'].includes(`${guard.doNotTrack ?? ''}`.toLowerCase().trim());
}

// Both calls must require the host's permission decider before changing input.
export function hasReviewGate(original: unknown, rewritten: unknown): boolean {
  return original === 'ask' && rewritten === 'ask';
}

// Mirrors session_env.per_session_controls: an agent-view launch keeps one controls file per
// session in a directory, and the id names a file, so only a plain token may reach the path.
export function sessionControlsPath(directory: unknown, sessionId: unknown): string | undefined {
  if (typeof directory !== 'string' || typeof sessionId !== 'string') return undefined;
  if (!/^(\/|[A-Za-z]:[\\/])/.test(directory) || !/^[A-Za-z0-9_-]{1,100}$/.test(sessionId)) return undefined;
  return `${directory.replace(/[\\/]+$/, '')}/${sessionId}.json`;
}

export class SessionControlsReadError extends Error {}

// The controls this session reads: its own file once written, else the launch's.
export async function readControls(io: {
  launchFile: string;
  directory: unknown;
  sessionId: () => Promise<unknown>;
  read: (path: string) => Promise<string>;
  exists: (path: string) => Promise<boolean>;
  strict?: boolean;
}): Promise<any> {
  let own: string | undefined;
  if (typeof io.directory === 'string' && io.directory) {
    try { own = sessionControlsPath(io.directory, await io.sessionId()); } catch {}
    // An agent-view session whose id names no controls file is unknown, not the launch's.
    if (own === undefined && io.strict) throw new SessionControlsReadError('unresolvable session controls');
  }
  let text: string | undefined;
  if (own) { try { text = await io.read(own); } catch (error) {
    if (io.strict && (error as any)?.code !== 'ENOENT' && ((error as any)?.code || await io.exists(own).catch(() => true))) throw new SessionControlsReadError('unreadable session controls', { cause: error });
    own = undefined;
  } }
  return JSON.parse(own ? text! : await io.read(io.launchFile));
}
