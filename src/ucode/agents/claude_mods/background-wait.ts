import type { On } from 'claude-code';

const TOOL_DELIVERY_MS = 10_000;

type Child = { progress: number; tools: Map<string, number> };

// Only observed work moves the finite native watchdog. Inactivity checks track
// individual children, so a busy sibling cannot conceal a stalled branch.
export class WaitState {
  children = new Map<string, Child>();
  activity = new Set<string>();
  idleSince?: number;
  idleMs = 0;
  timer?: { cancel(): void };
  active = false;
  writtenCeiling?: string;
  epoch = 0;
  ticking = false;
  tickDone?: Promise<void>;
  inspectionText?: string;
  inspectionAdmitted = false;
  inspection?: { turnId: string; started: number; steps: number };
  stoppingInspection = false;
  inspected = false;
  inspectionAt?: number;

  child(id: string, now: number): Child {
    let child = this.children.get(id);
    if (!child) this.children.set(id, child = { progress: now, tools: new Map() });
    return child;
  }

  progress(id?: string): void {
    if (this.active && id) this.activity.add(id);
  }

  stopObserving(): void {
    this.timer?.cancel();
    this.timer = undefined;
    this.epoch++;
    this.active = false;
    this.children.clear();
    this.activity.clear();
    this.idleSince = undefined;
  }

  reset(): void {
    this.stopObserving();
    this.inspection = undefined;
    this.inspectionText = undefined;
    this.inspectionAdmitted = false;
    this.stoppingInspection = false;
    this.inspected = false;
    this.inspectionAt = undefined;
  }
}

export function registerBackgroundWait(on: On, state: WaitState): void {
  on('session.append', { door: 'prompt' }, ($, e, next) => {
    if ((state.active || state.inspectionText) && !e.agentId) {
      const content = e.message.content;
      const text = Array.isArray(content) ? content.filter(b => b.type === 'text').map(b => b.text).join('\n') : '';
      // Native wraps plugin prompts before turn.start. Bind the inspection to
      // its authenticated append, so copied text in a person's turn is untouched.
      state.inspectionAdmitted = Boolean(state.inspectionText && text.includes(state.inspectionText)
        && e.origin?.kind === 'plugin' && 'name' in e.origin && e.origin.name === 'ug-smart-router');
    }
    return next(e);
  });
  on('tool.call', async ($, e, next) => {
    const epoch = state.epoch;
    const id = e.agentId;
    const key = e.tool_use_id;
    state.progress(id);
    try {
      if (state.active && id && key && e.tool === 'Bash'
          && typeof e.timeout === 'number' && Number.isSafeInteger(e.timeout) && e.timeout > 0) {
        const now = await $.clock.now();
        if (epoch === state.epoch) state.child(id, now).tools.set(key, now + e.timeout + TOOL_DELIVERY_MS);
      }
    } catch { state.stopObserving(); }
    try { return await next(e); }
    finally {
      if (epoch === state.epoch && id) {
        if (key) state.children.get(id)?.tools.delete(key);
        state.progress(id);
      }
    }
  });
  on('turn.start', async ($, e, next) => {
    if (!e.agentId && (state.active || state.inspectionText || state.inspection)) {
      state.idleSince = undefined;
      state.stoppingInspection = false;
      try {
        state.inspection = state.inspectionAdmitted && state.inspectionText && e.text?.includes(state.inspectionText)
          ? { turnId: e.turnId, started: state.inspectionAt ?? 0, steps: 0 }
          : undefined;
        state.inspectionAdmitted = false;
        if (state.inspection) {
          state.inspectionText = undefined;
          state.inspection.started = await $.clock.now();
        }
      } catch { state.stopObserving(); }
    }
    return next(e);
  });
}
