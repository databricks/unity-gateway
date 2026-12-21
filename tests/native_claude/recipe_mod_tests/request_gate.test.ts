import {expect, test} from 'claude-code/testing';
import {boundedRouteRead, GATE_PROTECTED_WAIT_MS, GATE_WAIT_MS, PendingCaptures, PROTECTED_CONFLICT, RequestGate, ROUTE_READ_DEADLINE_MS, RouteSettingsCache} from '../hooks/request_gate.ts';

function timers() {
  const pending = new Set<{ms: number; fire: () => void}>();
  return {
    after: (ms: number, fire: () => void) => {
      const timer = {ms, fire};
      pending.add(timer);
      return {cancel: () => pending.delete(timer)};
    },
    fire: (ms: number) => {
      const timer = [...pending].find(item => item.ms === ms)!;
      pending.delete(timer);
      timer.fire();
    },
  };
}

test('compatible bodies enter together', async () => {
  const gate = new RequestGate(), clock = timers();
  const first = (await gate.enter('uc', clock))!;
  const second = (await gate.enter('uc', clock))!;
  expect(first.degraded).toBe(false);
  expect(second.degraded).toBe(false);
  first.ready(); second.ready(); first.release(); second.release();
});

test('conflicting body waits for the holder', async () => {
  const gate = new RequestGate(), clock = timers();
  const holder = (await gate.enter('uc', clock))!;
  holder.ready();
  let entered = false;
  const waiting = gate.enter('legacy', clock).then(lease => {entered = true; return lease!;});
  await Promise.resolve();
  expect(entered).toBe(false);
  holder.release();
  const lease = await waiting;
  expect(entered).toBe(true);
  expect(lease.degraded).toBe(false);
  lease.release();
});

test('contention waits for preparation before degrading', async () => {
  const gate = new RequestGate(), clock = timers();
  const holder = (await gate.enter('uc', clock))!;
  let entered = false;
  const waiting = gate.enter('legacy', clock).then(lease => {entered = true; return lease!;});
  clock.fire(GATE_WAIT_MS);
  await Promise.resolve(); await Promise.resolve();
  expect(entered).toBe(false);
  holder.ready();
  const lease = await waiting;
  expect(lease.degraded).toBe(true);
  expect(lease.notice).toBe(true);
  lease.ready(); lease.release(); holder.release();
});

test('nonwaiting acquisition returns without disturbing the holder', async () => {
  const gate = new RequestGate(), clock = timers();
  const holder = (await gate.enter('uc', clock))!;
  expect(await gate.enter('legacy', {...clock, wait: false})).toBeUndefined();
  holder.release();
  const next = (await gate.enter('legacy', clock))!;
  expect(next.degraded).toBe(false);
  next.release();
});

for (const external of [false, true]) test(`${external ? 'caller' : 'gate'} deadline rejects a blocked acquisition`, async () => {
  const gate = new RequestGate(), clock = timers(), deadline = new AbortController();
  const holder = (await gate.enter('uc', clock))!;
  const waiting = gate.enter('legacy', {...clock, deadline: external ? deadline.signal : undefined}).catch(error => error);
  if (external) deadline.abort(); else {clock.fire(GATE_WAIT_MS); await Promise.resolve(); clock.fire(GATE_PROTECTED_WAIT_MS);}
  expect(await waiting).toBe(PROTECTED_CONFLICT);
  holder.release();
});

test('releasing without applying preserves the degraded notice', async () => {
  const gate = new RequestGate(), clock = timers();
  const holder = (await gate.enter('uc', clock))!;
  holder.ready();
  const waiting = gate.enter('legacy', clock);
  clock.fire(GATE_WAIT_MS);
  const first = (await waiting)!;
  expect(first.notice).toBe(true);
  first.release();
  const second = (await gate.enter('other', clock))!;
  expect(second.notice).toBe(true);
  second.ready(); second.release(); holder.release();
});


test('a conflicting waiter enters before later same-body arrivals', async () => {
  const gate = new RequestGate(), clock = timers();
  const holder = (await gate.enter('uc', clock))!;
  holder.ready();
  const first = gate.enter('legacy', clock);
  let compatibleEntered = false;
  const later = gate.enter('uc', clock).then(lease => {compatibleEntered = true; return lease!;});
  await Promise.resolve();
  expect(compatibleEntered).toBe(false);
  holder.release();
  const conflict = (await first)!;
  expect(compatibleEntered).toBe(false);
  conflict.release();
  const compatible = await later;
  expect(compatibleEntered).toBe(true);
  compatible.release();
});

test('cancelling one queued timer preserves the other waiter timer', async () => {
  const gate = new RequestGate(), clock = timers(), abort = new AbortController();
  const holder = (await gate.enter('uc', clock))!;
  holder.ready();
  const first = gate.enter('legacy', {...clock, signal: abort.signal}).catch(error => error);
  const second = gate.enter('other', clock);
  abort.abort();
  expect((await first).message).toBe('Request aborted');
  clock.fire(GATE_WAIT_MS);
  const admitted = (await second)!;
  expect(admitted.degraded).toBe(true);
  admitted.release(); holder.release();
});

test('an aborted waiter is removed and the next waiter proceeds', async () => {
  const gate = new RequestGate(), clock = timers(), abort = new AbortController();
  const holder = (await gate.enter('uc', clock))!;
  holder.ready();
  const first = gate.enter('legacy', {...clock, signal: abort.signal}).catch(error => error);
  const second = gate.enter('legacy', clock);
  abort.abort();
  expect((await first).message).toBe('Request aborted');
  holder.release();
  const admitted = (await second)!;
  expect(admitted.degraded).toBe(false);
  admitted.release();
});

test('an unchanged body shares after conflicting preparation finishes', async () => {
  const gate = new RequestGate(), clock = timers();
  const first = (await gate.enter('uc', clock))!;
  first.ready();
  const waiting = gate.enter('legacy', clock);
  clock.fire(GATE_WAIT_MS);
  const second = (await waiting)!;
  second.ready();
  const unchanged = (await gate.enter('uc', {...clock, unchanged: true}))!;
  expect(unchanged.degraded).toBe(true);
  unchanged.release(); second.release(); first.release();
});


test('route reads are bounded and cancel their own timer', async () => {
  const clock = timers();
  expect(await boundedRouteRead(clock.after, async () => 'ok')).toBe('ok');
  expect(await boundedRouteRead(clock.after, async () => {throw new Error('denied');})).toBeUndefined();
  const stalled = boundedRouteRead(clock.after, () => new Promise<string>(() => {}));
  clock.fire(ROUTE_READ_DEADLINE_MS);
  expect(await stalled).toBeUndefined();
});

test('only a uniquely matching capture releases a holder', () => {
  const captures = new PendingCaptures<string>(); let released = 0;
  const first = captures.hold('child', 'model', () => {released++;});
  const second = captures.hold('child', 'model', () => {released++;});
  expect(captures.has('child')).toBe(true); expect(captures.has('other')).toBe(false);
  captures.releaseMatching('child', model => model === 'model');
  expect(released).toBe(0);
  first();
  captures.releaseMatching('child', model => model === 'model');
  expect(released).toBe(2);
  second();
  const third = captures.hold('child', 'model', () => {released++;});
  captures.clear(); expect(captures.has('child')).toBe(false); expect(released).toBe(3); third(); expect(released).toBe(3);
});


test('settings snapshots are shared per turn and failed reads are retried', async () => {
  const cache = new RouteSettingsCache(); let reads = 0;
  const read = async () => {reads++; return reads === 1 ? undefined : {revision: reads};};
  expect(await cache.read('first', read)).toBeUndefined();
  expect(await cache.read('first', read)).toEqual({revision: 2});
  expect(await cache.read('first', read)).toEqual({revision: 2});
  expect(await cache.read('second', read)).toEqual({revision: 3});
  cache.clear();
  expect(await cache.read('first', read)).toEqual({revision: 4});
});

test('rejected and synchronously thrown reads can be retried', async () => {
  const cache = new RouteSettingsCache(); let asyncCalls = 0, syncCalls = 0;
  const rejected = async () => {if (++asyncCalls === 1) throw new Error('denied'); return {ok: true};};
  expect((await cache.read('async', rejected).catch(error => error)).message).toBe('denied');
  expect(await cache.read('async', rejected)).toEqual({ok: true});
  const thrown = () => {if (++syncCalls === 1) throw new Error('sync'); return Promise.resolve({ok: true});};
  expect(() => cache.read('sync', thrown)).toThrow('sync');
  expect(await cache.read('sync', thrown)).toEqual({ok: true});
  expect(asyncCalls).toBe(2); expect(syncCalls).toBe(2);
});

test('a capture holder releases its callback at most once', () => {
  const captures = new PendingCaptures<string>(); let calls = 0;
  const release = captures.hold('child', 'model', () => {calls++;});
  release(); release(); captures.releaseMatching('child', () => true);
  expect(calls).toBe(1);
});

test('later contention does not rearm a consumed degradation notice', async () => {
  const gate = new RequestGate(), clock = timers();
  const first = (await gate.enter('first', clock))!; first.ready();
  const waiting = gate.enter('second', clock); clock.fire(GATE_WAIT_MS);
  const second = (await waiting)!; expect(second.notice).toBe(true); first.release();
  let shared = false; const same = gate.enter('second', clock).then(lease => {shared = true; return lease!;});
  await Promise.resolve(); expect(shared).toBe(false); second.ready();
  const peer = await same; expect(peer.notice).toBe(false); peer.ready(); peer.release();
  const third = (await gate.enter('third', clock))!;
  const next = gate.enter('fourth', clock); clock.fire(GATE_WAIT_MS);
  await Promise.resolve(); await Promise.resolve(); third.ready();
  const fourth = (await next)!; expect(fourth.notice).toBe(false);
  fourth.release(); third.release(); second.release(); first.release();
});


test('clearing releases remaining holders after a failure', () => {
  const captures = new PendingCaptures<string>(); let released = 0;
  captures.hold('first', 'one', () => {throw new Error('denied');});
  captures.hold('second', 'two', () => {released++;});
  expect(captures.clear()).toBe(true); expect(released).toBe(1);
  captures.releaseMatching('second', () => true); expect(released).toBe(1); expect(captures.clear()).toBe(false);
});


test('a throwing release does not leave a stale capture match', () => {
  const captures = new PendingCaptures<string>(); let released = 0;
  const first = captures.hold('child', 'model', () => {throw new Error('denied');});
  expect(() => first()).toThrow('denied');
  captures.hold('child', 'model', () => {released++;});
  captures.releaseMatching('child', () => true); expect(released).toBe(1);
});
