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
  reject(new Error('denied')); expect((await failed).message).toBe('denied');
  expect(ownership.owns('new')).toBe(true);
  await ownership.write('caller', false, async () => {}); expect(ownership.owns('caller')).toBe(false);
  ownership.clear(); expect(ownership.owns('new')).toBe(false);
});


test('a pending update preserves the previous owned body until it completes', async () => {
  const ownership = new RecipeOwnership(), hold = latch();
  await ownership.write('old', true, async () => {});
  const pending = ownership.write('new', true, () => hold.wait);
  expect(ownership.owns('old')).toBe(true); expect(ownership.owns('new')).toBe(true);
  hold.open(); await pending;
  expect(ownership.owns('old')).toBe(false); expect(ownership.owns('new')).toBe(true);
});
