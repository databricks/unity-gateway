import {expect, test} from 'claude-code/testing';
import {GATE_WAIT_MS, PROTECTED_CONFLICT, RequestGate} from '../hooks/request_gate.ts';

function timers() {
  const pending = new Map<number, () => void>();
  return {
    after: (ms: number, fire: () => void) => {
      pending.set(ms, fire);
      return {cancel: () => pending.delete(ms)};
    },
    fire: (ms: number) => pending.get(ms)!(),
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

test('protected deadline rejects a blocked acquisition', async () => {
  const gate = new RequestGate(), clock = timers(), deadline = new AbortController();
  const holder = (await gate.enter('uc', clock))!;
  const waiting = gate.enter('legacy', {...clock, deadline: deadline.signal}).catch(error => error);
  deadline.abort();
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
