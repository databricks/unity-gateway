export const GATE_WAIT_MS = 1000;
export const PROTECTED_CONFLICT = Symbol();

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
export class RequestGate {
  private readonly building = new Map<string, number>();
  private readonly waiters: Waiter[] = [];
  private preparing = 0;
  private state: GateState = {kind: 'coordinating'};

  private wake(): void {
    for (const waiter of this.waiters) waiter.wake();
  }

  private canShareBody(body: string, unchanged: boolean): boolean {
    return this.building.has(body) &&
      (this.building.size === 1 || (unchanged && !this.preparing));
  }

  private isBlocked(body: string, unchanged: boolean, waiter: Waiter): boolean {
    if (this.canShareBody(body, unchanged)) return false;
    if (this.state.kind === 'degraded') return this.preparing > 0 || this.waiters[0] !== waiter;
    return this.building.size > 0 || this.waiters[0] !== waiter;
  }

  async enter(body: string, {after, signal, wait = true, unchanged = false, deadline}: GateOptions): Promise<GateLease | undefined> {
    const waiter: Waiter = {wake: () => {}};
    this.waiters.push(waiter);
    const blocked = () => this.isBlocked(body, unchanged, waiter);
    let timedOut = false;
    const timer = wait && blocked() ? after(GATE_WAIT_MS, () => {
      timedOut = true;
      this.wake();
    }) : undefined;
    try {
      while (blocked()) {
        if (deadline?.aborted) throw PROTECTED_CONFLICT;
        if (timedOut) {
          this.state = {kind: 'degraded', notice: true};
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
      timer?.cancel();
      this.waiters.splice(this.waiters.indexOf(waiter), 1);
      this.wake();
    }
  }
}
