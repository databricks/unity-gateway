import type { On } from 'claude-code';

// The native test facade cannot drive host closure or post-append continuations.
export function registeredHandlers() {
  const handlers = new Map<string, { filter: Record<string, unknown>; run: any }[]>();
  const on = ((event: string, ...args: any[]) => {
    const entries = handlers.get(event) ?? [];
    entries.push({ filter: args.length === 2 ? args[0] : {}, run: args.at(-1) });
    handlers.set(event, entries);
  }) as On;
  const emit = async (engine: any, event: string, input: any,
    bottom = async (_input: any): Promise<any> => ({})): Promise<any> => {
    const entries = (handlers.get(event) ?? []).filter(({ filter }) => Object.entries(filter)
      .every(([key, value]) => Array.isArray(value) ? value.includes(input[key]) : value === input[key]));
    const next = async (index: number, value: any): Promise<any> => index === entries.length
      ? bottom(value) : entries[index].run(engine, value, (forwarded: any) => next(index + 1, forwarded));
    return next(0, input);
  };
  return { on, emit };
}

export function formElement(form: any, key: string): any {
  const element = form?.children?.find((child: any) => child?.key === key);
  if (!element) throw new Error(`Expected rendered form element "${key}"`);
  return element;
}

export function formComponents() {
  return Object.fromEntries(['Box', 'Text', 'Input', 'Button', 'Select']
    .map(kind => [kind, (props: any) => ({ kind, ...props })]));
}

export function deferred<T = void>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

export async function waitForStart(started: Promise<void>, operation: string): Promise<void> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    await Promise.race([
      started,
      new Promise<never>((_, reject) => {
        timer = setTimeout(() => reject(new Error(`Timed out waiting for ${operation}`)), 10_000);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
}
