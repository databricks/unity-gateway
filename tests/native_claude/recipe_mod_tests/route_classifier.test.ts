import type {EngineInterface} from 'claude-code';
import {expect, test} from 'claude-code/testing';
import {classifyRoute, matchesCaptureModel, supportsDispatch} from '../hooks/route_classifier.ts';

function engine(env: Record<string, string>, settings: Record<string, unknown> = {}) {
  return {env: {get: async (name: string) => env[name]}, settings: {read: async () => settings},
    session: {model: async () => 'system.ai.root'}, clock: {after: () => ({cancel() {}})}} as unknown as EngineInterface;
}

for (const [model, legacy] of [['system.ai.model', false], ['databricks-model', true]] as const)
test(`classifies ${model}`, async () => {
  expect((await classifyRoute(engine({}), {flags: {}, model, legacyWire: false})).legacy).toBe(legacy);
});

test('native default takes precedence over an override of the family alias', async () => {
  const $ = engine({ANTHROPIC_DEFAULT_SONNET_MODEL: 'system.ai.target'}, {modelOverrides: {sonnet: 'databricks-model'}});
  const route = await classifyRoute($, {flags: {}, model: 'sonnet', legacyWire: false});
  expect(route.targetModel).toBe('system.ai.target'); expect(route.legacy).toBe(false);
});

test('unreadable alias default uses unclassified behavior', async () => {
  const $ = engine({}); $.env.get = async name => {if (name === 'ANTHROPIC_DEFAULT_SONNET_MODEL') throw new Error('denied'); return undefined;};
  const route = await classifyRoute($, {flags: {}, model: 'sonnet', legacyWire: false});
  expect(route.legacy).toBeUndefined(); expect(route.targetModel).toBe('sonnet');
});

test('matches stock native alias resolution without accepting another family', () => {
  expect(matchesCaptureModel('sonnet', 'claude-sonnet-5-5')).toBe(true);
  expect(matchesCaptureModel('sonnet', 'claude-opus-5-5')).toBe(false);
  expect(matchesCaptureModel('sonnet', 'system.ai.sonnet')).toBe(false);
  expect(matchesCaptureModel('custom.model', 'custom.model')).toBe(true);
});


test('dispatch capture starts at the supported native patch', () => {
  expect(supportsDispatch('2.1.320')).toBe(false);
  expect(supportsDispatch('2.1.321')).toBe(true);
  expect(supportsDispatch(undefined)).toBe(false);
});
