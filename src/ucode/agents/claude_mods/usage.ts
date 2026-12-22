export const TOKEN_KEYS = ['input_tokens', 'output_tokens', 'cache_creation_input_tokens', 'cache_read_input_tokens'] as const;
export const CACHE_SPLIT_KEYS = ['ephemeral_5m_input_tokens', 'ephemeral_1h_input_tokens'] as const;
export const REQUEST_HISTORY_LIMIT = 200;
export type Totals = Record<(typeof TOKEN_KEYS)[number], number> & {
  cache_creation?: Partial<Record<(typeof CACHE_SPLIT_KEYS)[number], number>>;
};

export const num = (value: unknown): number =>
  typeof value === 'number' && Number.isFinite(value) ? value : 0;

export function validTokenUsage(usage: any): boolean {
  const optionalTokens = (value: unknown): boolean => value === undefined
    || (typeof value === 'number' && Number.isInteger(value) && value >= 0);
  if (!usage || typeof usage !== 'object' || Array.isArray(usage)
    || !TOKEN_KEYS.every(key => optionalTokens(usage[key]))) return false;
  const split = usage.cache_creation;
  const hasCounts = TOKEN_KEYS.some(key => usage[key] !== undefined);
  if (split === undefined) return hasCounts;
  return split !== null && typeof split === 'object'
    && !Array.isArray(split) && CACHE_SPLIT_KEYS.every(key => optionalTokens(split[key]))
    && (hasCounts || CACHE_SPLIT_KEYS.some(key => split[key] !== undefined))
    && (usage.cache_creation_input_tokens === undefined
      || CACHE_SPLIT_KEYS.reduce((sum, key) => sum + num(split[key]), 0) <= usage.cache_creation_input_tokens);
}

export function validUsageEntry(entry: any): boolean {
  return ['agent', 'baseline', 'served'].every(key => typeof entry?.[key] === 'string' && entry[key])
    && (entry?.routed === undefined || typeof entry.routed === 'boolean')
    && validTokenUsage(entry?.usage);
}

export function normalizeUsage(usage: any): Totals {
  const counts = Object.fromEntries(TOKEN_KEYS.map(key => [key, num(usage[key])])) as Totals;
  const split = usage.cache_creation;
  if (usage.cache_creation_input_tokens === undefined) {
    counts.cache_creation_input_tokens = CACHE_SPLIT_KEYS.reduce((sum, key) => sum + num(split?.[key]), 0);
  }
  if (split && typeof split === 'object') {
    counts.cache_creation = {};
    for (const key of CACHE_SPLIT_KEYS) if (key in split) counts.cache_creation[key] = num(split[key]);
  }
  return counts;
}

export function accumulateUsage<T extends {usage: Totals}>(entries: Map<string, T>, key: string, request: T): void {
  let entry = entries.get(key);
  if (!entry) {
    entry = {...request, usage: normalizeUsage({})};
    entries.set(key, entry);
  }
  for (const token of TOKEN_KEYS) entry.usage[token] = num(entry.usage[token]) + request.usage[token];
  if (request.usage.cache_creation) {
    const sums = entry.usage.cache_creation ?? {};
    for (const token of CACHE_SPLIT_KEYS) if (token in request.usage.cache_creation) sums[token] = num(sums[token]) + num(request.usage.cache_creation[token]);
    entry.usage.cache_creation = sums;
  }
}
