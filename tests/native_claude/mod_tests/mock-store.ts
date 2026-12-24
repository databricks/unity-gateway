import type { On } from 'claude-code';

// A fresh conversation id per call: each register() instance keeps its own saved-OFF memory, and
// distinct ids keep tests that share a file independent.
let conversations = 0;
export const conversationId = () => `conversation-${conversations++}`;

// An in-memory plugin store. Reads or writes can be made to fail to model an unavailable store.
export function mockStore(on: On, seed: Record<string, unknown> = {}, failure: { read?: boolean; write?: boolean; keys?: boolean } = {}) {
  const store: Record<string, unknown> = { ...seed };
  const calls = { keys: 0, ops: 0 };
  on('store.get', (_, e) => (calls.ops++, failure.read ? { deny: 'store unavailable' } : { value: store[e.key] }));
  on('store.keys', () => {
    calls.keys += 1;
    calls.ops += 1;
    return failure.read || failure.keys ? { deny: 'store unavailable' } : { value: Object.keys(store) };
  });
  on('store.set', (_, e) => {
    calls.ops += 1;
    if (failure.write) return { deny: 'store unavailable' };
    store[e.key] = e.value;
    return { value: undefined };
  });
  on('store.delete', (_, e) => {
    calls.ops += 1;
    if (failure.write) return { deny: 'store unavailable' };
    delete store[e.key];
    return { value: undefined };
  });
  // Resolves once the store has seen no call for several event-loop turns, so a background task that
  // only talks to the store (like the saved-choice prune) has finished.
  const settled = async () => {
    for (let quiet = 0; quiet < 5;) {
      const seen = calls.ops;
      await new Promise(resolve => setTimeout(resolve, 0));
      quiet = seen === calls.ops ? quiet + 1 : 0;
    }
  };
  return { store, calls, settled, failRead: (fail: boolean) => { failure.read = fail; }, failWrite: (fail: boolean) => { failure.write = fail; } };
}
