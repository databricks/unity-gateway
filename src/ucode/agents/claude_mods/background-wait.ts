import type { On } from 'claude-code';
import { startHelperTool } from './smart-routing-status.ts';

const TOOL_DELIVERY_MS = 10_000;
// The wall-clock budget of one inspection turn; the step bound lives in register.ts.
export const GRACE_MS = 60_000;
// Shared by the observation timer and the inspection deadline's failure paths.
export const SUPERVISION_STOPPED_MESSAGE = 'Background supervision stopped; the native wait limit still applies.';
// The plugin identity native attributes to prompt-door appends.
export const PLUGIN_NAME = 'ug-smart-router';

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
  inspectionTimer?: { cancel(): void };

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
    this.inspectionTimer?.cancel();
    this.inspectionTimer = undefined;
    this.inspectionText = undefined;
    this.inspectionAdmitted = false;
    this.stoppingInspection = false;
    this.inspected = false;
    this.inspectionAt = undefined;
  }
}

export function carriesInspectionText(text: unknown, inspection: string | undefined): boolean {
  // Any prompt carrying the watchdog's inspection text is that inspection turn, so it
  // is never a user request. Containment matches how the inspection is bound to its
  // authenticated append: wrapped or merged text still carries it.
  return inspection !== undefined && typeof text === 'string' && text.includes(inspection);
}

export function registerBackgroundWait(on: On, state: WaitState): void {
  on('session.append', { door: 'prompt' }, ($, e, next) => {
    if ((state.active || state.inspectionText) && !e.agentId) {
      const content = e.message.content;
      const text = Array.isArray(content) ? content.filter(b => b.type === 'text').map(b => b.text).join('\n') : '';
      // Native wraps plugin prompts before turn.start. Bind the inspection to
      // its authenticated append, so copied text in a person's turn is untouched.
      const carries = carriesInspectionText(text, state.inspectionText);
      const admitted = carries && e.origin?.kind === 'plugin' && 'name' in e.origin && e.origin.name === PLUGIN_NAME;
      // An append that does not carry the inspection text cannot be a copy of
      // it, so unrelated queued prompts keep the admission until the
      // inspection's own turn starts; a copy revokes it.
      if (admitted) state.inspectionAdmitted = true;
      else if (carries) state.inspectionAdmitted = false;
    }
    return next(e);
  });
  on('tool.call', async ($, e, next) => {
    const epoch = state.epoch;
    const id = e.agentId;
    const key = e.tool_use_id;
    const finishActivity = startHelperTool(id, e.tool);
    if (finishActivity) $.ui.invalidate('ui.render');
    state.progress(id);
    try {
      if (state.active && id && key && e.tool === 'Bash'
          && typeof e.timeout === 'number' && Number.isSafeInteger(e.timeout) && e.timeout > 0) {
        const now = await $.clock.now();
        if (epoch === state.epoch) state.child(id, now).tools.set(key, now + e.timeout + TOOL_DELIVERY_MS);
      }
    } catch {
      state.stopObserving();
      $.ui.log(SUPERVISION_STOPPED_MESSAGE);
    }
    try { return await next(e); }
    finally {
      finishActivity?.();
      if (finishActivity) $.ui.invalidate('ui.render');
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
        state.inspection = state.inspectionAdmitted && carriesInspectionText(e.text, state.inspectionText)
          ? { turnId: e.turnId, started: 0, steps: 0 }
          : undefined;
        if (state.inspection) {
          state.inspectionAdmitted = false;
          state.inspectionText = undefined;
          state.inspection.started = await $.clock.now();
          state.inspectionTimer?.cancel();
          // The inspection's wall-clock bound is independent of supervision, so an
          // observation failure cannot remove it.
          state.inspectionTimer = $.clock.every(GRACE_MS, async () => {
            state.inspectionTimer?.cancel();
            // Claim the abort before awaiting it; a failed attempt is consumed, not retried.
            if (!state.inspection || state.stoppingInspection) return;
            state.stoppingInspection = true;
            try { await $.turn.abort({ turnId: state.inspection.turnId }); }
            catch {
              // A failed abort stops supervision, like the observation timer's failure path.
              state.stopObserving();
              $.ui.log(SUPERVISION_STOPPED_MESSAGE);
            }
          });
        } else {
          state.inspectionTimer?.cancel();
          state.inspectionTimer = undefined;
        }
      } catch {
        state.stopObserving();
        $.ui.log(SUPERVISION_STOPPED_MESSAGE);
      }
    }
    return next(e);
  });
}
