import type { On } from 'claude-code';

// A fresh conversation id per call: each register() instance keeps its own saved-OFF memory, and
// distinct ids keep tests that share a file independent.
let conversations = 0;
export const conversationId = () => `conversation-${conversations++}`;

// An in-memory plugin store. Reads or writes can be made to fail to model an unavailable store.
export function mockStore(on: On, seed: Record<string, unknown> = {}, failure: { read?: boolean; write?: boolean } = {}) {
  const store: Record<string, unknown> = { ...seed };
  on('store.get', (_, e) => failure.read ? { deny: 'store unavailable' } : { value: store[e.key] });
  on('store.set', (_, e) => {
    if (failure.write) return { deny: 'store unavailable' };
    store[e.key] = e.value;
    return { value: undefined };
  });
  on('store.delete', (_, e) => {
    if (failure.write) return { deny: 'store unavailable' };
    delete store[e.key];
    return { value: undefined };
  });
  return { store, failRead: (fail: boolean) => { failure.read = fail; }, failWrite: (fail: boolean) => { failure.write = fail; } };
}
