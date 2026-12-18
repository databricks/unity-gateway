import type {EngineInterface} from 'claude-code';
import {boundedRouteRead} from './request_gate.ts';

const FAMILY_ALIAS = /^(opus|sonnet|haiku|fable)(\[1m\])?$/;

type RouteOptions = {
  flags: Record<string, unknown> | null;
  model?: string;
  legacyWire: boolean;
  readSettings?: () => Promise<Readonly<Record<string, unknown>> | undefined>;
};

function isLegacyRoute(target: string): boolean {
  const parts = target.split('.', 3);
  return target.startsWith('databricks-') || parts.length < 3 || parts.some(part => !part);
}

export function matchesCaptureModel(expected: string, actual: unknown): boolean {
  if (typeof actual !== 'string') return false;
  if (expected === actual) return true;
  const family = FAMILY_ALIAS.exec(expected)?.[1];
  return !!family && actual.startsWith('claude-') && actual.split('-').includes(family);
}

export async function classifyRoute($: EngineInterface, {flags, model, legacyWire, readSettings}: RouteOptions) {
  let legacy: boolean | undefined, targetModel = model;
  const alias = typeof model === 'string' && FAMILY_ALIAS.test(model);
  const bounded = <T>(read: () => Promise<T>) => boundedRouteRead((ms, fire) => $.clock.after(ms, fire), read);
  if (!legacyWire && flags !== null) {
    const headers = await $.env.get('ANTHROPIC_CUSTOM_HEADERS').catch(() => undefined);
    const provider = /^\s*databricks-model-provider-service\s*:\s*([^\r\n]+)$/im.exec(headers ?? '')?.[1].trim();
    if (provider) legacy = isLegacyRoute(provider);
    else {
      const [selected, settings] = await Promise.all([
        model === undefined ? bounded(() => $.session.model()) : Promise.resolve(model),
        alias ? Promise.resolve({} as Readonly<Record<string, unknown>>) : readSettings ? readSettings() : bounded(() => $.settings.read()),
      ]);
      if (typeof selected === 'string' && settings && typeof settings === 'object' && !Array.isArray(settings)) {
        const family = selected.replace(/\[1m\]$/, '');
        if (FAMILY_ALIAS.test(selected)) {
          const familyDefaults: Record<string, () => Promise<string | undefined>> = {
            opus: () => $.env.get('ANTHROPIC_DEFAULT_OPUS_MODEL'), sonnet: () => $.env.get('ANTHROPIC_DEFAULT_SONNET_MODEL'),
            haiku: () => $.env.get('ANTHROPIC_DEFAULT_HAIKU_MODEL'), fable: () => $.env.get('ANTHROPIC_DEFAULT_FABLE_MODEL')};
          let aliasTarget: string | undefined, unreadable = false;
          try { aliasTarget = await familyDefaults[family](); } catch { unreadable = true; }
          targetModel = aliasTarget || selected;
          legacy = unreadable ? undefined : aliasTarget ? isLegacyRoute(aliasTarget) : true;
        } else {
          const overrides = settings.modelOverrides as Record<string, unknown> | undefined;
          const override = overrides?.[selected] ?? overrides?.[family];
          targetModel = typeof override === 'string' && override ? override : selected;
          legacy = isLegacyRoute(targetModel);
        }
      }
    }
  }
  return {legacy, targetModel, alias};
}

export function supportsDispatch(version: string | undefined): boolean {
  const match = /^(\d+)\.(\d+)\.(\d+)/.exec(version ?? '');
  if (!match) return false;
  const major = Number(match[1]), minor = Number(match[2]), patch = Number(match[3]);
  return major > 2 || major === 2 && (minor > 1 || minor === 1 && patch >= 321);
}
