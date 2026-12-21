import {DEFAULT_MODEL_FIELD, RECIPE_FIELD} from './constants.ts';

const FAMILY_ALIAS = /^(opus|sonnet|haiku|fable)(\[1m\])?$/;
const ENGINE_FETCH_MIN_PATCH = 321;

type RouteInput = {
  flags: Record<string, unknown> | null;
  model?: string;
  selected?: string;
  settings?: Readonly<Record<string, unknown>>;
  provider?: string;
  aliasTarget?: string;
  unreadable: boolean;
  legacyWire: boolean;
};

export function isFamilyAlias(model: unknown): model is string {
  return typeof model === 'string' && FAMILY_ALIAS.test(model);
}

export function providerFromHeaders(headers: string | undefined): string | undefined {
  return /^[ \t]*databricks-model-provider-service[ \t]*:[ \t]*([^\r\n]+)$/im.exec(headers ?? '')?.[1].trim();
}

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

export function captureMatcher(raw: string): ((item: {model: string; body: Record<string, unknown>}) => boolean) | undefined {
  let body: Record<string, unknown>;
  try { body = JSON.parse(raw); } catch { return undefined; }
  if (body?.stream !== true) return undefined;
  return item => matchesCaptureModel(item.model, body.model) &&
    (RECIPE_FIELD in body) === (RECIPE_FIELD in item.body) && body[RECIPE_FIELD] === item.body[RECIPE_FIELD] &&
    (!(DEFAULT_MODEL_FIELD in item.body) || body[DEFAULT_MODEL_FIELD] === item.body[DEFAULT_MODEL_FIELD]);
}

export function classifyRoute({flags, model, selected, settings, provider, aliasTarget, unreadable, legacyWire}: RouteInput) {
  let legacy: boolean | undefined, targetModel = model;
  const alias = isFamilyAlias(model);
  if (!legacyWire && flags !== null) {
    if (provider) legacy = isLegacyRoute(provider);
    else if (typeof selected === 'string' && settings && typeof settings === 'object' && !Array.isArray(settings)) {
      const family = selected.replace(/\[1m\]$/, '');
      if (isFamilyAlias(selected)) {
        targetModel = aliasTarget || selected;
        if (unreadable) legacy = undefined;
        else if (aliasTarget) legacy = isLegacyRoute(aliasTarget);
        else legacy = true;
      } else if (!unreadable) {
        const overrides = settings.modelOverrides as Record<string, unknown> | undefined;
        const override = overrides?.[selected] ?? overrides?.[family];
        targetModel = typeof override === 'string' && override ? override : selected;
        legacy = isLegacyRoute(targetModel);
      }
    }
  }
  return {legacy, targetModel, alias};
}

export function supportsDispatch(version: string | undefined): boolean {
  const match = /^(\d+)\.(\d+)\.(\d+)/.exec(version ?? '');
  if (!match) return false;
  const major = Number(match[1]), minor = Number(match[2]), patch = Number(match[3]);
  return major > 2 || major === 2 && (minor > 1 || minor === 1 && patch >= ENGINE_FETCH_MIN_PATCH);
}
