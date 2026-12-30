export const GATE_WAIT_MS = 1000;
export const GATE_PROTECTED_WAIT_MS = 9000;
export const PROTECTED_CONFLICT = Symbol('PROTECTED_CONFLICT');

export type GateLease = {
  release: () => void;
  ready: (applied?: boolean) => void;
  degraded: boolean;
  notice: boolean;
};

type GateOptions = {
  after: (ms: number, fire: () => void) => {cancel: () => void};
  signal?: AbortSignal;
  wait?: boolean;
  unchanged?: boolean;
  deadline?: AbortSignal;
};

type GateState = {kind: 'coordinating'} | {kind: 'degraded'; notice: boolean};
type Waiter = {wake: () => void};

// Different bodies wait for existing holders in coordinating mode. In degraded mode,
// different bodies may coexist, but a conflicting writer waits for preparation to finish.
// Queued writers retain their order even when a later body matches an active holder.
export class RequestGate {
  private readonly building = new Map<string, number>();
  private readonly waiters: Waiter[] = [];
  private preparing = 0;
  private state: GateState = {kind: 'coordinating'};

  private wake(): void {
    for (const waiter of this.waiters) waiter.wake();
  }

  private canShareBody(body: string, unchanged: boolean, waiter: Waiter): boolean {
    // A pending notice has one claimant until its body is prepared.
    const noticePending = this.state.kind === 'degraded' && this.state.notice && this.preparing > 0;
    return !noticePending && this.waiters[0] === waiter && this.building.has(body) &&
      (this.building.size === 1 || (unchanged && !this.preparing));
  }

  private isBlocked(body: string, unchanged: boolean, waiter: Waiter): boolean {
    if (this.canShareBody(body, unchanged, waiter)) return false;
    if (this.state.kind === 'degraded') return this.preparing > 0 || this.waiters[0] !== waiter;
    return this.building.size > 0 || this.waiters[0] !== waiter;
  }

  async enter(body: string, {after, signal, wait = true, unchanged = false, deadline}: GateOptions): Promise<GateLease | undefined> {
    const waiter: Waiter = {wake: () => {}};
    this.waiters.push(waiter);
    const blocked = () => this.isBlocked(body, unchanged, waiter);
    const internalDeadline = !deadline && wait && blocked() ? new AbortController() : undefined;
    const hardTimer = internalDeadline ? after(GATE_PROTECTED_WAIT_MS, () => internalDeadline.abort()) : undefined;
    deadline ??= internalDeadline?.signal;
    let timedOut = false;
    const timer = wait && blocked() ? after(GATE_WAIT_MS, () => {
      timedOut = true;
      this.wake();
    }) : undefined;
    try {
      while (blocked()) {
        if (deadline?.aborted) throw PROTECTED_CONFLICT;
        if (timedOut) {
          if (this.state.kind !== 'degraded') this.state = {kind: 'degraded', notice: true};
          timedOut = false;
          if (!blocked()) break;
        }
        if (!wait) return undefined;
        await new Promise<void>((resolve, reject) => {
          const cleanup = () => {
            signal?.removeEventListener('abort', abort);
            deadline?.removeEventListener('abort', expire);
          };
          const abort = () => {
            cleanup();
            reject(new Error('Request aborted'));
          };
          const expire = () => {
            cleanup();
            reject(PROTECTED_CONFLICT);
          };
          waiter.wake = () => {
            cleanup();
            resolve();
          };
          if (signal?.aborted) {
            abort();
            return;
          }
          if (deadline?.aborted) {
            expire();
            return;
          }
          signal?.addEventListener('abort', abort, {once: true});
          deadline?.addEventListener('abort', expire, {once: true});
        });
      }
      if (signal?.aborted) throw new Error('Request aborted');
      this.building.set(body, (this.building.get(body) ?? 0) + 1);
      const degraded = this.state.kind === 'degraded';
      const notice = this.state.kind === 'degraded' && this.state.notice;
      this.preparing++;
      let prepared = false;
      let released = false;
      const ready = (applied: boolean = true) => {
        if (!prepared) {
          prepared = true;
          if (applied && notice && this.state.kind === 'degraded') this.state.notice = false;
          this.preparing--;
          this.wake();
        }
      };
      const release = () => {
        if (released) return;
        released = true;
        ready(false);
        const remaining = this.building.get(body)! - 1;
        if (remaining) this.building.set(body, remaining);
        else this.building.delete(body);
        if (!this.building.size) this.state = {kind: 'coordinating'};
        this.wake();
      };
      return {ready, release, degraded, notice};
    } finally {
      timer?.cancel(); hardTimer?.cancel();
      this.waiters.splice(this.waiters.indexOf(waiter), 1);
      this.wake();
    }
  }
}

export const ROUTE_READ_DEADLINE_MS = 500;

export async function boundedRouteRead<T>(after: GateOptions['after'], read: () => Promise<T>): Promise<T | undefined> {
  let timer: {cancel: () => void} | undefined;
  try {
    const deadline = new Promise<undefined>((resolve) => {
      timer = after(ROUTE_READ_DEADLINE_MS, () => resolve(undefined));
    });
    return await Promise.race([Promise.resolve().then(read), deadline]);
  } catch {
    return undefined;
  } finally {
    timer?.cancel();
  }
}

export class PendingCaptures<T> {
  private readonly pending = new Map<string, Array<{value: T; release: () => void}>>();

  hold(agent: string, value: T, release: () => void): () => void {
    const holder = {value, release: () => {}};
    let released = false;
    holder.release = () => {
      if (released) return;
      released = true;
      try {
        release();
      } finally {
        const entries = this.pending.get(agent)?.filter(item => item !== holder) ?? [];
        if (entries.length) this.pending.set(agent, entries);
        else this.pending.delete(agent);
      }
    };
    this.pending.set(agent, [...(this.pending.get(agent) ?? []), holder]);
    return holder.release;
  }

  has(agent: string): boolean {
    return this.pending.has(agent);
  }

  releaseMatching(agent: string, matches: (value: T) => boolean): void {
    const found = this.pending.get(agent)?.filter(item => matches(item.value));
    if (found?.length === 1) found[0]!.release();
  }

  // Return true when a holder release failed, after attempting every release.
  clear(): boolean {
    let releaseFailed = false;
    for (const entries of [...this.pending.values()]) for (const holder of entries) {
      try { holder.release(); } catch { releaseFailed = true; }
    }
    this.pending.clear();
    return releaseFailed;
  }
}

export class RouteSettingsCache {
  private readonly reads = new Map<string, Promise<Readonly<Record<string, unknown>> | undefined>>();

  read(turnId: string, read: () => Promise<Readonly<Record<string, unknown>> | undefined>): Promise<Readonly<Record<string, unknown>> | undefined> {
    let cached = this.reads.get(turnId);
    if (!cached) {
      try {
        cached = read().then(value => {
          if ((!value || typeof value !== 'object' || Array.isArray(value)) && this.reads.get(turnId) === cached) this.reads.delete(turnId);
          return value;
        }, error => {
          if (this.reads.get(turnId) === cached) this.reads.delete(turnId);
          throw error;
        });
      } catch (error) {
        this.reads.delete(turnId);
        throw error;
      }
      this.reads.set(turnId, cached);
      if (this.reads.size > 128) this.reads.delete(this.reads.keys().next().value!);
    }
    return cached;
  }

  clear(): void {
    this.reads.clear();
  }
}
