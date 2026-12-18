import {expect, test} from 'claude-code/testing';
import {RecipeOwnership} from '../hooks/recipe_ownership.ts';
import {latch} from './fixtures.ts';

test('reserves ownership before an asynchronous write completes', async () => {
  const ownership = new RecipeOwnership(), hold = latch();
  const pending = ownership.write('ug-body', true, () => hold.wait);
  expect(ownership.owns('ug-body')).toBe(true);
  expect(ownership.owns('caller-body')).toBe(false);
  hold.open(); await pending;
});

test('failed writes restore ownership without overwriting a newer write', async () => {
  const ownership = new RecipeOwnership();
  await ownership.write('old', true, async () => {});
  let reject!: (error: Error) => void;
  const failed = ownership.write('pending', true, () => new Promise((_resolve, fail) => {reject = fail;})).catch(error => error);
  await ownership.write('new', true, async () => {});
  reject(new Error('denied')); expect((await failed).message).toBe('denied'); expect(ownership.owns('pending')).toBe(false);
  expect(ownership.owns('new')).toBe(true);
});


test('a pending update preserves the previous owned body until it completes', async () => {
  const ownership = new RecipeOwnership(), hold = latch();
  await ownership.write('old', true, async () => {});
  const pending = ownership.write('new', true, () => hold.wait);
  expect(ownership.owns('old')).toBe(true); expect(ownership.owns('new')).toBe(true);
  hold.open(); await pending;
  expect(ownership.owns('old')).toBe(false); expect(ownership.owns('new')).toBe(true);
});

for (const caller of ['caller', null, 7] as const) test(`restores caller recipe ${caller} through successive UG writes`, async () => {
  const ownership = new RecipeOwnership(), prior = {smart_router_recipe_name: caller, other: 'keep'};
  await ownership.write('ug-first', true, async () => {}, 'caller-body', prior);
  await ownership.write('ug-second', true, async () => {}, 'ug-first', {smart_router_recipe_name: 'task_v3'});
  const body: Record<string, unknown> = {smart_router_recipe_name: 'task_v3', other: 'keep'};
  ownership.restore('ug-second', body); expect(body).toEqual(prior);
});

test('removes only an owned recipe when the caller supplied none', async () => {
  const ownership = new RecipeOwnership(); await ownership.write('ug', true, async () => {}, undefined, {other: 'keep'});
  const body: Record<string, unknown> = {smart_router_recipe_name: 'task_v3', other: 'keep'};
  ownership.restore('ug', body); expect(body).toEqual({other: 'keep'});
});


test('restoring an unowned body leaves it unchanged', () => {
  const ownership = new RecipeOwnership(), body = {smart_router_recipe_name: 'caller'};
  ownership.restore('unowned', body); expect(body).toEqual({smart_router_recipe_name: 'caller'});
});


test('a non-owning write does not claim the caller body', async () => {
  const ownership = new RecipeOwnership(); await ownership.write('caller', false, async () => {});
  expect(ownership.owns('caller')).toBe(false);
});

test('clear discards an owned body', async () => {
  const ownership = new RecipeOwnership(); await ownership.write('owned', true, async () => {});
  expect(ownership.owns('owned')).toBe(true); ownership.clear(); expect(ownership.owns('owned')).toBe(false);
});
