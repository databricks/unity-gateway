import type { On } from 'claude-code';

export const TOOL_DELIVERY_MS = 10_000;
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
}
