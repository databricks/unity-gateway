import {expect, test} from 'claude-code/testing';
import {captureMatcher, classifyRoute, isFamilyAlias, matchesCaptureModel, providerFromHeaders, supportsDispatch} from '../hooks/route_classifier.ts';

for (const [model, legacy] of [['system.ai.model', false], ['databricks-model', true]] as const)
test(`classifies ${model}`, () => {
  expect(classifyRoute({flags: {}, model, selected: model, settings: {}, unreadable: false, legacyWire: false}).legacy).toBe(legacy);
});

test('native default takes precedence over an override of the family alias', () => {
  const route = classifyRoute({flags: {}, model: 'sonnet', selected: 'sonnet', settings: {modelOverrides: {sonnet: 'databricks-model'}}, aliasTarget: 'system.ai.target', unreadable: false, legacyWire: false});
  expect(route.targetModel).toBe('system.ai.target'); expect(route.legacy).toBe(false);
});

test('unreadable alias default uses unclassified behavior', () => {
  const route = classifyRoute({flags: {}, model: 'sonnet', selected: 'sonnet', settings: {}, unreadable: true, legacyWire: false});
  expect(route.legacy).toBeUndefined(); expect(route.targetModel).toBe('sonnet');
});

test('matches stock native alias resolution without accepting another family', () => {
  expect(isFamilyAlias('sonnet[1m]')).toBe(true);
  expect(matchesCaptureModel('sonnet', 'claude-sonnet-5-5')).toBe(true);
  expect(matchesCaptureModel('sonnet', 'claude-opus-5-5')).toBe(false);
  expect(matchesCaptureModel('sonnet', 'system.ai.sonnet')).toBe(false);
  expect(matchesCaptureModel('custom.model', 'custom.model')).toBe(true);
});

test('capture matching checks only top-level streaming request fields', () => {
  const match = captureMatcher('{"model":"claude-sonnet-5-5","stream":true,"smart_router_recipe_name":"task_v3","messages":[{"model":"other"}]}')!;
  expect(match({model: 'sonnet', body: {smart_router_recipe_name: 'task_v3'}})).toBe(true);
  expect(match({model: 'sonnet', body: {smart_router_recipe_name: 'other'}})).toBe(false);
  const expected = {model: 'sonnet', body: {smart_router_recipe_name: 'task_v3', default_model: 'system.ai.root'}};
  expect(match(expected)).toBe(false);
  expect(captureMatcher('{"model":"claude-sonnet-5-5","stream":true,"smart_router_recipe_name":"task_v3","default_model":"other"}')!(expected)).toBe(false);
  expect(captureMatcher('{"model":"claude-sonnet-5-5","stream":true,"smart_router_recipe_name":"task_v3","default_model":"system.ai.root"}')!(expected)).toBe(true);
  expect(captureMatcher('{bad')).toBeUndefined();
  expect(captureMatcher('{"model":"claude-sonnet-5-5","stream":false}')).toBeUndefined();
  expect(providerFromHeaders('databricks-model-provider-service: system.ai.provider')).toBe('system.ai.provider');
  expect(providerFromHeaders('User-Agent: test\r\nDatabricks-Model-Provider-Service: system.ai.provider\r\nX-Other: value\r\n')).toBe('system.ai.provider');
  expect(providerFromHeaders('databricks-model-provider-service:\r\nX-Other: value\r\n')).toBeUndefined();
});

test('dispatch capture starts at the supported native patch', () => {
  expect(supportsDispatch('2.1.320')).toBe(false);
  expect(supportsDispatch('2.1.321')).toBe(true);
  expect(supportsDispatch('2.2.0')).toBe(true); expect(supportsDispatch('3.0.0')).toBe(true);
  expect(supportsDispatch(undefined)).toBe(false);
});


test('unreadable settings never classify a non-alias model', () => {
  const route = classifyRoute({flags: {}, model: 'system.ai.model', selected: 'system.ai.model', settings: {}, unreadable: true, legacyWire: false});
  expect(route.legacy).toBeUndefined();
});

test('provider header overrides the selected model classification', () => {
  const provider = providerFromHeaders('Databricks-Model-Provider-Service: system.ai.provider');
  const route = classifyRoute({flags: {}, model: 'databricks-model', selected: 'databricks-model', settings: {}, provider, unreadable: false, legacyWire: false});
  expect(route.legacy).toBe(false);
});

for (const [flags, legacyWire] of [[null, false], [{}, true], [null, true]] as const)
test(`provider does not classify when flags are ${flags === null ? 'null' : 'set'} and legacyWire is ${legacyWire}`, () => {
  const provider = providerFromHeaders('Databricks-Model-Provider-Service: system.ai.provider');
  const route = classifyRoute({flags, model: 'databricks-model', selected: 'databricks-model', settings: {}, provider, unreadable: false, legacyWire});
  expect(route.legacy).toBeUndefined(); expect(route.targetModel).toBe('databricks-model');
});
