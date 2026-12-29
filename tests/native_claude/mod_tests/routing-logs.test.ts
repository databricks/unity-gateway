import { expect, test } from 'claude-code/testing';
import {
  AUTO_RETRY_HINT, ROUTE_VALIDATION_FAILED_REASON, ROUTE_VALIDATION_FAILED_ROW, ROUTE_VALIDATION_ON_ROW, ROUTE_VALIDATION_ROW, modelReason, routeValidationReason,
} from '../hooks/routing-logs.ts';

const options = { ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1', logsCommand: ['/bin/ug', 'smart-router-logs'] };
const pane = {
  plugin: 'ug-smart-router', component: 'Pane', requestId: 'smart-router-logs', surface: 'terminal',
  props: { title: 'Smart Router logs', isFocused: true, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 20 }, view: {} },
} as const;
const command = { command: 'smart-router', args: 'logs' };
const now = Date.now() / 1000;
const records = [
  { decision_id: 'd1', at: now - 2 * 3600, preview: 'older task', selected_model: 'system.ai.claude-sonnet', selected_model_display_name: 'claude-sonnet', routing_ms: 1400 },
  { decision_id: 'd2', at: now - 5, preview: null, selected_model: 'databricks-fast', selected_model_display_name: 'fast', routing_ms: 250 },
];
const decision = {
  v: 1,
  decision: {
    v: 1, type: 'decision', decision_id: 'd1', at: 1000, harness: 'claude', kind: 'subagent',
    session_id: 'session-one', tool_use_id: 't1',
    prompt: { preview: 'Recorded prompt preview', sha256: 'a'.repeat(64), length: 23 },
    original: { model: null, subagent_type: 'Explore' },
    selected_model: 'system.ai.claude-sonnet', canonical_model: 'claude-sonnet',
    selected_model_display_name: 'claude-sonnet', requested_model: 'system.ai.claude-opus',
    // The reader names the selection by its canonical id; candidates name their service id.
    candidates: [
      { model: 'system.ai.claude-sonnet', harness: 'claude', display_name: 'system.ai.claude-sonnet' },
      { model: 'system.ai.glm-5', harness: 'claude', display_name: 'system.ai.glm-5' },
    ],
    router_name: 'router', routing_ms: 840, rationale: 'Because it is a search.', raw_rationale: null,
  },
};
const explanation = {
  selected_model: 'claude-sonnet',
  session_id: 'session-one',
  tool_use_id: 't1',
  summary: 'Sonnet is the best fit for this search task.',
  task_understanding: ['Search the source tree', 'Report the relevant implementation'],
  models: [
    { id: 'claude-sonnet', name: 'Claude Sonnet', selected: true, considered: true,
      reason: 'Strong fit for repository analysis.', quality_estimate: 0.91,
      estimated_cost_usd: 0.0000004, routing_score: 0.82,
      components: { quality: 0.91 }, difference_from_winner: { quality: 0 } },
    { id: 'glm-5', name: 'GLM 5', selected: false, considered: true,
      reason: 'Lower expected quality for this task.', quality_estimate: 0.78,
      estimated_cost_usd: 0.002, routing_score: 0.71,
      components: { quality: 0.78 }, difference_from_winner: { quality: -0.13 } },
  ],
  formula: 'quality - cost penalty',
};

test('opens and refreshes session rows newest first', { options }, async ($, on) => {
  const opened: unknown[] = [];
  let count = 0;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', ($, e) => { opened.push(e); return { value: { isPlaced: true } }; });
  on('process.run', ($, e) => {
    expect(e.argv).toEqual(['/bin/ug', 'smart-router-logs', '--session', 'session-one']);
    count++;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: count === 1 ? records : [] }) } };
  });
  expect((await $.command.run(command)).text).toBe('Smart Router logs opened.');
  expect(opened[0]).toMatchObject({ id: pane.requestId, title: pane.props.title, focus: true, closeOnEscape: true });
  const ui = await $.ui.mount(pane);
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('2 routed prompts this session');
  expect(tree).toContain('  2h ago  ');
  expect(tree).toContain('just now  ');
  expect(tree).not.toMatch(/\d{2}:\d{2}/);
  expect(tree.indexOf('(prompt not recorded)')).toBeGreaterThanOrEqual(0);
  expect(tree.indexOf('older task')).toBeGreaterThanOrEqual(0);
  expect(tree.indexOf('(prompt not recorded)')).toBeLessThan(tree.indexOf('older task'));
  expect(tree).toContain('claude-sonnet');
  expect(tree).toContain('fast');
  expect(tree).not.toContain('1.4s');
  expect(tree).not.toContain('0.3s');
  // Rows are pressable Buttons labeled with the age, the preview, and the short model.
  expect(tree).toContain('"type":"Button"');
  // Each row fills bodyColumns exactly, so the model name is right-aligned.
  expect(tree).toContain(`"key":"d2","label":"just now  ${'(prompt not recorded)'.padEnd(80 - 'fast'.length - 12)}  fast"`);
  expect(tree).toContain(`"key":"d1","label":"  2h ago  ${'older task'.padEnd(80 - 'claude-sonnet'.length - 12)}  claude-sonnet"`);
  await $.command.run(command);
  expect(JSON.stringify(await ui.drawn())).toContain('No routed subagents in this session yet.');
  expect(count).toBe(2);
  await ui.unmount();
});

test('rows show the routed effort beside the model', { options }, async ($, on) => {
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: [
    { ...records[0], effort: 'high' },
    { ...records[0], decision_id: 'd3', effort: 'turbo' },
  ] }) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('claude-sonnet · high');
  // A level Claude does not accept is dropped rather than shown.
  expect(tree).not.toContain('turbo');
  await ui.unmount();
});

test('uses reader display names while matching candidates by raw identity', { options }, async ($, on) => {
  const desktopAlias = 'anthropic-aigw-115121115116101109.097105.103108109045053045051';
  const hintedDesktopAlias = `${desktopAlias}[1m]`;
  const customAlias = 'anthropic-aigw-109097105110.100101102097117108116.109121095109111100101108';
  const legacyAlias = 'anthropic-aigw-12345678-system.ai.databricks-gpt-5-6-sol';
  const overview = [{ ...records[0], selected_model: desktopAlias, selected_model_display_name: 'reader-selected' }];
  const detailRecord = {
    ...decision,
    decision: {
      ...decision.decision,
      selected_model: desktopAlias,
      selected_model_display_name: 'reader-selected',
      candidates: [
        { model: desktopAlias, harness: 'claude', display_name: 'reader-selected' },
        { model: hintedDesktopAlias, harness: 'claude', display_name: 'reader-selected' },
        { model: customAlias, harness: 'claude', display_name: 'main.default.my_model' },
        { model: legacyAlias, harness: 'claude', display_name: 'gpt-5-6-sol' },
        { model: 'anthropic-aigw-999', harness: 'claude' },
      ],
    },
  };
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => ({ value: {
    exitCode: 0, stderr: '', stdout: JSON.stringify(e.argv.includes('--decision')
      ? detailRecord : { v: 1, decisions: overview }),
  } }));

  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  let tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('reader-selected');
  expect(tree).not.toContain(desktopAlias);
  await ui.press({ key: 'd1' });
  tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('"children":["reader-selected"]');
  expect(tree).not.toContain('systemaiglm-5-3');
  expect(tree).toContain('● reader-selected');
  expect(tree).toContain('○ reader-selected');
  expect(tree).toContain('main.default.my_model');
  expect(tree).toContain('gpt-5-6-sol');
  expect(tree).toContain('anthropic-aigw-999');
  expect(tree).not.toContain(desktopAlias);
  expect(tree).not.toContain(legacyAlias);
  await ui.unmount();
});

test('the decision detail shows the canonical model and the service it resolves from', { options }, async ($, on) => {
  const detailRecord = {
    ...decision,
    decision: {
      ...decision.decision,
      selected_model: 'main.default.leellyluna',
      selected_model_display_name: 'gpt-6-luna',
      selected_model_source: 'main.default.leellyluna',
      candidates: [
        { model: 'system.ai.gpt-6-sol', harness: 'claude', display_name: 'system.ai.gpt-6-sol' },
        { model: 'main.default.leellyluna', harness: 'claude', display_name: 'main.default.leellyluna' },
      ],
    },
  };
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => ({ value: {
    exitCode: 0, stderr: '', stdout: JSON.stringify(e.argv.includes('--decision') ? detailRecord : { v: 1, decisions: records }),
  } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('"props":{"dimColor":true},"children":["Selected Model: "]');
  expect(tree).toContain('"children":["gpt-6-luna"]');
  expect(tree).toContain('"props":{"dimColor":true},"children":["Model Source: "]');
  expect(tree).toContain('"children":["main.default.leellyluna"]');
  expect(tree).toContain('○ system.ai.gpt-6-sol');
  expect(tree).toContain('● main.default.leellyluna');
  await ui.unmount();
});

test('invalid optional display fields fall back to the recorded model unmodified', { options }, async ($, on) => {
  const alias = 'anthropic-aigw-12345678-system.ai.original';
  const detailRecord = {
    ...decision,
    decision: {
      ...decision.decision,
      selected_model_display_name: { invalid: true },
      candidates: [
        { model: decision.decision.selected_model, display_name: null },
        { model: alias, display_name: '' },
        { model: 'databricks-plain', display_name: 42 },
        { model: 'system.ai.blank', display_name: '   ' },
      ],
    },
  };
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => ({ value: {
    exitCode: 0, stderr: '', stdout: JSON.stringify(e.argv.includes('--decision')
      ? detailRecord : { v: 1, decisions: [{ ...records[0], selected_model_display_name: false }] }),
  } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  expect(JSON.stringify(await ui.drawn())).toContain('system.ai.claude-sonnet');
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('● system.ai.claude-sonnet');
  expect(tree).toContain(`○ ${alias}`);
  expect(tree).toContain('○ databricks-plain');
  expect(tree).toContain('○ system.ai.blank');
  expect(tree).not.toContain('Could not load');
  await ui.unmount();
});

const validation = {
  v: 1, type: 'route_validation', validation_id: 'c1', at: now - 120, harness: 'claude', session_id: 'session-one',
  router_name: 'stable', routing_unsupported_reason: 'insufficient_eligible_options',
  eligible_route_options: [{ model: 'system.ai.claude-sonnet', harness: 'claude' }],
  ineligible_route_options: [
    { model: 'system.ai.claude-haiku-4-5', harness: 'claude', reason: 'model_not_in_recipe' },
    { model: 'gpt-x', harness: 'codex', reason: 'harness_not_supported' },
    { model: 'main.custom', harness: 'claude', reason: 'future_reason' },
  ],
  available_route_options: [
    { model: 'system.ai.claude-sonnet', harness: 'claude_code' },
    { model: 'databricks-glm-5', harness: 'claude_code' },
  ],
  validation_ms: 1234,
};

test('a route validation row opens its detail without another read', { options }, async ($, on) => {
  const runs: string[][] = [];
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => {
    runs.push(e.argv);
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records, route_validations: [validation, { validation_id: 1 }] }) } };
  });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  let tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain(`"key":"c1","label":"  2m ago  ${ROUTE_VALIDATION_ROW}"`);
  expect(tree.indexOf('"key":"d2"')).toBeLessThan(tree.indexOf('"key":"c1"'));
  expect(tree.indexOf('"key":"c1"')).toBeLessThan(tree.indexOf('"key":"d1"'));
  await ui.press({ key: 'c1' });
  expect(runs).toHaveLength(1);
  tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('"children":["Reason: "]');
  expect(tree).toContain('At least two supported models are required. Please reach out to your workspace admin');
  expect(tree).toContain('"children":["Validation Time: "]');
  expect(tree).toContain('1.2s');
  expect(tree).toContain('✓ system.ai.claude-sonnet');
  expect(tree).toContain('✗ system.ai.claude-haiku-4-5  Not available in Smart Router');
  expect(tree).toContain('"✗ gpt-x"');
  expect(tree).toContain('✗ main.custom  Not eligible for routing');
  expect(tree.indexOf('Supported models')).toBeLessThan(tree.indexOf('  databricks-glm-5'));
  await ui.press({ key: 'back' });
  expect(JSON.stringify(await ui.drawn())).toContain('"key":"c1"');
  await ui.unmount();
});

test('validation options use reader names and tolerate missing or invalid names', { options }, async ($, on) => {
  const check = {
    ...validation,
    eligible_route_options: [{ model: 'encoded-eligible', harness: 'claude', display_name: 'reader-eligible' }],
    ineligible_route_options: [{ model: 'encoded-ineligible', harness: 'claude', reason: 'model_not_in_recipe', display_name: 'reader-ineligible' }],
    available_route_options: [
      { model: 'encoded-available', harness: 'claude', display_name: 'reader-available' },
      { model: 'system.ai.old', harness: 'claude' },
      { model: 'databricks-invalid', harness: 'claude', display_name: [] },
    ],
  };
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', () => ({ value: {
    exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: [], route_validations: [check] }),
  } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'c1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('✓ reader-eligible');
  expect(tree).toContain('✗ reader-ineligible  Not available in Smart Router');
  expect(tree).toContain('  reader-available');
  expect(tree).toContain('  system.ai.old');
  expect(tree).toContain('  databricks-invalid');
  expect(tree).not.toContain('encoded-');
  await ui.unmount();
});

const failedValidation = {
  v: 1, type: 'route_validation', validation_id: 'c2', at: now - 120, harness: 'claude', session_id: 'session-one',
  router_name: 'stable', routing_unsupported_reason: null, validation_failed: true,
  validation_failure_reason: 'Smart Router returned an error (HTTP 500)',
  eligible_route_options: [], ineligible_route_options: [], available_route_options: [], validation_ms: 1234,
};

const AUTO_OPTIONS = {
  ...options, ENABLE_SMART_ROUTER_AUTO_MODE: '1',
  autoPicker: JSON.stringify({ model: 'ug-auto', mainModel: 'system.ai.claude-sonnet', storeKey: 'main', description: '', models: [] }),
  validateCommand: ['/bin/ug', 'validate'],
};
const { validateCommand: _, ...AUTO_WITHOUT_RETRY } = AUTO_OPTIONS;

for (const [reason, shown, mode] of [
  ['Smart Router returned an error (HTTP 500)', 'Smart Router returned an error (HTTP 500)', ''],
  [null, ROUTE_VALIDATION_FAILED_REASON, ''],
  ["Smart Router didn't respond in time", "Smart Router didn't respond in time", ' in Auto'],
  ["Smart Router didn't respond in time", "Smart Router didn't respond in time", ' in Auto without a validate command'],
] as const) test(`a failed route validation row with reason ${reason}${mode} opens a detail with no model lists`, { options: mode === ' in Auto' ? AUTO_OPTIONS : mode ? AUTO_WITHOUT_RETRY : options }, async ($, on) => {
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  const validation = { ...failedValidation, validation_failure_reason: reason };
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: [], route_validations: [validation] }) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  let tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain(`"key":"c2","label":"  2m ago  ${ROUTE_VALIDATION_FAILED_ROW}"`);
  expect(tree).not.toContain(ROUTE_VALIDATION_ROW);
  await ui.press({ key: 'c2' });
  tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain(shown);
  expect(tree).not.toContain('Smart Routing does not support this agent');
  expect(tree).toContain('"children":["Validation Time: "]');
  expect(tree).toContain('1.2s');
  expect(tree).not.toContain('Models');
  expect(tree).not.toContain('Supported models');
  // Only Auto with a validate command can retry a failed check, by choosing Auto again.
  if (mode === ' in Auto') expect(tree).toContain(AUTO_RETRY_HINT);
  else expect(tree).not.toContain(AUTO_RETRY_HINT);
  await ui.unmount();
});

test('an unsupported route validation row in Auto offers no retry', { options: AUTO_OPTIONS }, async ($, on) => {
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: [], route_validations: [validation] }) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'c1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('At least two supported models are required');
  expect(tree).not.toContain(AUTO_RETRY_HINT);
  await ui.unmount();
});

test('route validation reasons map codes and pass server sentences through', () => {
  expect(routeValidationReason('INCOMPLETE_REQUIRED_OPTIONS')).toBe('Required models are missing from this list');
  expect(routeValidationReason('Smart Routing supports at most 20 distinct model services'))
    .toBe('Smart Routing supports at most 20 distinct model services');
  for (const reason of ['some_new_code', 'toString', null]) {
    expect(routeValidationReason(reason)).toBe("Smart Routing does not support this agent's model list.");
  }
  expect(modelReason('excluded_by_policy')).toBe('Excluded by routing policy');
  expect(modelReason('toString')).toBe('Not eligible for routing');
});

test('a fail-closed denial row is listed and opens as denied', { options }, async ($, on) => {
  const denied = { decision_id: 'd9', at: now - 1, preview: 'blocked task', selected_model: null, unselected: true, routing_ms: 10000 };
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(e.argv.includes('--decision')
    ? { v: 1, decision: { ...decision.decision, decision_id: 'd9', selected_model: null, unselected: true, selected_model_display_name: 'denied', candidates: [], rationale: '(denied: router returned no usable pick)' } }
    : { v: 1, decisions: [denied, { ...denied, decision_id: 'd8', preview: 'unmarked', unselected: undefined }] }) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  const list = JSON.stringify(await ui.drawn());
  expect(list).toContain('blocked task');
  expect(list).toContain('denied'); // a row without a display name still names the denial
  expect(list).toContain('0 routed prompts this session');
  expect(list).not.toContain('unmarked');
  await ui.press({ key: 'd9' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('denied: no model selected (router returned no usable pick)');
  expect(tree).not.toContain('Selected Model');
  expect(tree).not.toContain('Could not load this routing decision.');
  await ui.unmount();
});

test('pressing a row fetches the decision and Back returns to the list', { options }, async ($, on) => {
  const runs: string[][] = [];
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('env.get', () => ({ value: undefined }));
  on('ui.log', () => ({ value: undefined }));
  on('process.run', ($, e) => {
    runs.push(e.argv);
    if (e.argv.includes('--decision')) return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify(decision) } };
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records }) } };
  });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  expect(runs[1]).toEqual(['/bin/ug', 'smart-router-logs', '--session', 'session-one', '--decision', 'd1']);
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Recorded prompt preview');
  // Labels are dim and sit in one fixed-width column ('Launched Effort: ' is the
  // longest label; the width is its length plus a one-space gutter) that never
  // shrinks, and each value fills the rest of the row so values align.
  expect(tree).toContain('"props":{"dimColor":true},"children":["Prompt preview: "]');
  expect(tree).toContain('"props":{"dimColor":true},"children":["Agent type: "]');
  expect(tree).toContain('"props":{"width":18,"flexShrink":0}');
  expect(tree).toContain('"props":{"flexGrow":1}');
  expect(tree.indexOf('Prompt preview: ')).toBeLessThan(tree.indexOf('Agent type: '));
  expect(tree).not.toContain('SHA-256');
  expect(tree).not.toContain('Full prompt is not stored.');
  // The routing outcome is three labeled lines in order.
  expect(tree.indexOf('Selected Model: ')).toBeGreaterThanOrEqual(0);
  expect(tree.indexOf('Agent type: ')).toBeLessThan(tree.indexOf('Selected Model: '));
  expect(tree.indexOf('Selected Model: ')).toBeLessThan(tree.indexOf('Routing Time: '));
  expect(tree.indexOf('0.8s')).toBeLessThan(tree.indexOf('Rationale: '));
  expect(tree.indexOf('Rationale: ')).toBeLessThan(tree.indexOf('Because it is a search.'));
  expect(tree).toContain('"props":{"dimColor":true},"children":["Selected Model: "]');
  // Without a canonical name that differs from the selection, no source line is shown.
  expect(tree).not.toContain('Model Source: ');
  expect(tree).toContain('"props":{"dimColor":true},"children":["Routing Time: "]');
  expect(tree).toContain('"props":{"dimColor":true},"children":["Rationale: "]');
  // The record's requested model differs from the selection, yet no Requested line is shown.
  expect(tree).not.toContain('Requested:');
  expect(tree).toContain('Because it is a search.');
  expect(tree).toContain('● system.ai.claude-sonnet');
  expect(tree).toContain('○ system.ai.glm-5');
  await ui.press({ key: 'back' });
  expect(JSON.stringify(await ui.drawn())).toContain('2 routed prompts this session');
  await ui.press({ key: 'd1' });
  await $.command.run(command);
  expect(JSON.stringify(await ui.drawn())).toContain('2 routed prompts this session');
  await ui.unmount();
});

test('the decision detail compares only validated candidates and reveals estimates on request', { options }, async ($, on) => {
  const runs: (readonly string[])[] = [];
  const explained = {
    ...decision,
    decision: {
      ...decision.decision,
      selected_model_display_name: 'shared label',
      candidates: decision.decision.candidates.map(candidate => ({ ...candidate, display_name: 'shared label' })),
      explanation,
    },
  };
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => {
    expect(e.argv).toEqual(runs.length === 0
      ? ['/bin/ug', 'smart-router-logs', '--session', 'session-one']
      : ['/bin/ug', 'smart-router-logs', '--session', 'session-one', '--decision', 'd1']);
    runs.push(e.argv);
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
      runs.length === 1 ? { v: 1, decisions: records } : explained,
    ) } };
  });
  await $.command.run(command);
  expect(runs.length).toBe(1);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  expect(runs.length).toBe(2);

  let tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('● shared label');
  expect(tree).toContain('○ shared label');
  expect(tree).toContain('Routing explanation');
  expect(tree).toContain('Sonnet is the best fit for this search task.');
  expect(tree).toContain('Search the source tree');
  expect(tree).toContain('Claude Sonnet — considered');
  expect(tree).not.toContain('Est. cost:');
  expect(tree).not.toContain('Scoring formula:');

  await ui.select({ key: 'compare-model', value: 'glm-5' });
  expect(runs.length).toBe(2);
  tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('GLM 5 — considered');
  expect(tree).toContain('Lower expected quality for this task.');
  expect(tree).not.toContain('Est. cost:');

  await ui.press({ key: 'numbers' });
  expect(runs.length).toBe(2);
  tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Quality estimate: 0.780');
  expect(tree).toContain('Est. cost: 0.002 USD');
  expect(tree).toContain('Scoring formula: quality - cost penalty');
  await ui.press({ key: 'numbers' });
  expect(runs.length).toBe(2);
  expect(JSON.stringify(await ui.drawn())).not.toContain('Scoring formula:');
  await ui.select({ key: 'compare-model', value: 'claude-sonnet' });
  expect(runs.length).toBe(2);
  await ui.press({ key: 'numbers' });
  expect(runs.length).toBe(2);
  expect(JSON.stringify(await ui.drawn())).toContain('Est. cost: <0.000001 USD');
  await ui.press({ key: 'numbers' });
  expect(runs.length).toBe(2);
  await ui.unmount();
});

test('the comparison selector preserves gateway and full dotted catalog identities', { options }, async ($, on) => {
  const cases = [
    {
      selected: 'anthropic-aigw-c442a48-system.ai.databricks-gpt-5-5[1m]',
      candidates: [
        'system.ai.databricks-gpt-5-4[1m]',
        'anthropic-aigw-c442a48-system.ai.databricks-gpt-5-5[1m]',
      ],
      ids: ['databricks-gpt-5-4', 'databricks-gpt-5-5'],
      selectedId: 'databricks-gpt-5-5', otherId: 'databricks-gpt-5-4',
    },
    {
      selected: 'main.default.acme.model-b[1m]',
      candidates: ['main.default.acme.model-a', 'main.default.acme.model-b[1m]'],
      ids: ['main.default.acme.model-a', 'main.default.acme.model-b[1m]'],
      selectedId: 'main.default.acme.model-b[1m]', otherId: 'main.default.acme.model-a',
    },
    {
      selected: 'main.default.model-b[1m]',
      candidates: ['main.default.model-a', 'main.default.model-b[1m]'],
      ids: ['main.default.model-a', 'main.default.model-b'],
      selectedId: 'main.default.model-b', otherId: 'main.default.model-a',
    },
    {
      selected: 'main.default.model-c[1m]',
      candidates: ['main.default.model-c', 'main.default.model-c[1m]'],
      ids: ['main.default.model-c', 'main.default.model-c[1m]'],
      selectedId: 'main.default.model-c[1m]', otherId: 'main.default.model-c',
    },
    {
      // Both literal names are offered, so the bare winner names the other model.
      selected: 'main.default.model-c[1m]',
      candidates: ['main.default.model-c', 'main.default.model-c[1m]'],
      ids: ['main.default.model-c', 'main.default.model-c[1m]'],
      selectedId: 'main.default.model-c', otherId: 'main.default.model-c[1m]', rejected: true,
    },
    {
      selected: 'anthropic-aigw-01234567-system.ai.model-b[1m]',
      candidates: ['system.ai.model-a', 'anthropic-aigw-01234567-system.ai.model-b[1m]'],
      ids: ['model-a', 'model-b'], selectedId: 'model-b', otherId: 'model-a',
    },
  ];
  let caseIndex = 0;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => {
    const current = cases[caseIndex];
    const detail = {
      ...decision,
      decision: {
        ...decision.decision,
        selected_model: current.selected,
        candidates: current.candidates.map(model => ({ model, harness: 'claude' })),
        explanation: {
          session_id: 'session-one', tool_use_id: 't1', selected_model: current.selectedId,
          summary: 'The selected model matches the offered catalog.', task_understanding: [],
          models: current.ids.map((id, index) => ({
            id, name: `Catalog model ${index}`, selected: id === current.selectedId,
            considered: true, reason: `Reason ${index}`,
          })),
        },
      },
    };
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
      e.argv.includes('--decision') ? detail : { v: 1, decisions: records },
    ) } };
  });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  for (caseIndex = 0; caseIndex < cases.length; caseIndex++) {
    await ui.press({ key: 'd1' });
    let tree = JSON.stringify(await ui.drawn());
    if ('rejected' in cases[caseIndex]) {
      expect(tree).toContain('No detailed routing explanation is available.');
      expect(tree).not.toContain('The selected model matches the offered catalog.');
      if (caseIndex + 1 < cases.length) await ui.press({ key: 'back' });
      continue;
    }
    expect(tree).toContain('The selected model matches the offered catalog.');
    expect(tree).not.toContain('No detailed routing explanation is available.');
    await ui.select({ key: 'compare-model', value: cases[caseIndex].otherId });
    tree = JSON.stringify(await ui.drawn());
    expect(tree).toContain(`Catalog model ${cases[caseIndex].ids.indexOf(cases[caseIndex].otherId)} — considered`);
    if (caseIndex + 1 < cases.length) await ui.press({ key: 'back' });
  }
  await ui.unmount();
});

test('invalid explanation identity, selected model, catalog, or numbers keep the routed detail', { options }, async ($, on) => {
  const extraModel = { id: 'extra-model', name: 'Extra', selected: false, considered: false, reason: 'Not offered.' };
  const invalid = [
    { ...explanation, session_id: 'another-session' },
    { ...explanation, tool_use_id: 'another-call' },
    { ...explanation, evidence: { tool_use_id: 'another-call' } },
    { ...explanation, summary: '界'.repeat(22000) },
    { ...explanation, selected_model: 'claude-opus' },
    { ...explanation, models: [...explanation.models, extraModel] },
    { ...explanation, models: [explanation.models[0]] },
    { ...explanation, models: [explanation.models[0], explanation.models[0]] },
    { ...explanation, models: explanation.models.map(model => ({ ...model, selected: true })) },
    { ...explanation, models: explanation.models.map(model => ({ ...model, selected: false })) },
    { ...explanation, models: explanation.models.map(model => ({ ...model, considered: false })) },
    { ...explanation, models: [{ ...explanation.models[0], quality_estimate: Number.NaN }, explanation.models[1]] },
  ];
  let index = -1;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('--decision')
      ? { ...decision, decision: { ...decision.decision, explanation: invalid[index] } }
      : { v: 1, decisions: records },
  ) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  for (index = 0; index < invalid.length; index++) {
    await ui.press({ key: 'd1' });
    const tree = JSON.parse(JSON.stringify(await ui.drawn())) as {
      children: Array<{ props?: { flexDirection?: string } }>;
    };
    const selectedRow = tree.children.find(row => row.props?.flexDirection === 'row'
      && JSON.stringify(row).includes('Selected Model: ')
      && JSON.stringify(row).includes('claude-sonnet'));
    expect(selectedRow).toBeDefined();
    const rendered = JSON.stringify(tree);
    expect(rendered).toContain('Because it is a search.');
    expect(rendered).toContain('No detailed routing explanation is available.');
    expect(rendered).not.toContain('Sonnet is the best fit for this search task.');
    if (index + 1 < invalid.length) await ui.press({ key: 'back' });
  }
  await ui.unmount();
});

test('ignores a late decision load after a newer selection', { options }, async ($, on) => {
  let releaseOld: (() => void) | undefined;
  const oldResult = new Promise(resolve => {
    releaseOld = () => resolve({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(decision) } });
  });
  const newestDecision = {
    ...decision,
    decision: { ...decision.decision, decision_id: 'd2', prompt: { preview: 'newer decision', sha256: 'b'.repeat(64), length: 14 } },
  };
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => {
    if (e.argv.includes('--decision')) {
      if (e.argv.includes('d1')) return oldResult;
      return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify(newestDecision) } };
    }
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records }) } };
  });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  const oldLoad = ui.press({ key: 'd1' });
  await ui.press({ key: 'd2' });
  expect(JSON.stringify(await ui.drawn())).toContain('newer decision');
  releaseOld?.();
  await oldLoad;
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('newer decision');
  expect(tree).not.toContain('Recorded prompt preview');
  await ui.unmount();
});

test('ignores a late decision load after rerunning logs', { options }, async ($, on) => {
  let releaseOld: (() => void) | undefined;
  let signalStarted: (() => void) | undefined;
  const started = new Promise<void>(resolve => { signalStarted = resolve; });
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => {
    if (e.argv.includes('--decision')) {
      return new Promise(resolve => {
        releaseOld = () => resolve({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(decision) } });
        signalStarted?.();
      });
    }
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records }) } };
  });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  const oldLoad = ui.press({ key: 'd1' });
  await started;
  await $.command.run(command);
  releaseOld?.();
  await oldLoad;
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('2 routed prompts this session');
  expect(tree).not.toContain('Recorded prompt preview');
  await ui.unmount();
});

test('never shows the requested model even when it differs from the selection', { options }, async ($, on) => {
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => {
    if (e.argv.includes('--decision')) {
      return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
        ...decision,
        decision: { ...decision.decision, rationale: '  ', prompt: { ...decision.decision.prompt, preview: null } },
      }) } };
    }
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records }) } };
  });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).not.toContain('Requested:');
  expect(tree).not.toContain('claude-opus');
  expect(tree).toContain('(prompt not recorded)');
  expect(tree).toContain('"props":{"dimColor":true},"children":["Rationale: "]');
  expect(tree).toContain('No rationale returned.');
  await ui.unmount();
});

test('a decision that fails to load shows an error with a way back', { options }, async ($, on) => {
  const logs: string[] = [];
  let decisionStdout = '{"v":1,"error":"decision not found"}';
  let decisionExit = 1;
  let decisionTruncated = false;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('ui.log', ($, e) => { logs.push(e.text); return { value: undefined }; });
  on('process.run', ($, e) => {
    if (e.argv.includes('--decision')) {
      return { value: { exitCode: decisionExit, stderr: '', stdout: decisionStdout, isStdoutTruncated: decisionTruncated } };
    }
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records }) } };
  });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  const invalidId = JSON.stringify({ ...decision, decision: { ...decision.decision, decision_id: 'different-id' } });
  const failures = [
    ['{"v":1,"error":"decision not found"}', 1, false],
    ['not json', 0, false],
    ['{"v":1,"decision":{"v":1}}', 0, false],
    [invalidId, 0, false],
    [JSON.stringify(decision), 0, true],
  ] as const;
  for (const [index, [stdout, exitCode, truncated]] of failures.entries()) {
    decisionStdout = stdout;
    decisionExit = exitCode;
    decisionTruncated = truncated;
    await ui.press({ key: 'd1' });
    const failedTree = JSON.stringify(await ui.drawn());
    expect(failedTree).toContain('Could not load this routing decision.');
    // The reader CLI's own error envelope is surfaced under the generic notice.
    expect(failedTree.includes('decision not found')).toBe(index === 0);
    await ui.press({ key: 'back' });
    expect(JSON.stringify(await ui.drawn())).toContain('2 routed prompts this session');
  }
  expect(logs).toHaveLength(5);
  await ui.unmount();
});

test('truncates long previews for the pane width', { options }, async ($, on) => {
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    v: 1, decisions: [{ ...records[0], preview: 'A'.repeat(200) }],
  }) } }));
  await $.command.run(command);
  const ui = await $.ui.mount({ ...pane, props: { ...pane.props, bodyColumns: 40 } });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('…');
  expect(tree).not.toContain('A'.repeat(40));
  await ui.unmount();
  const { bodyColumns: _omitted, ...fallbackProps } = pane.props;
  const fallback = await $.ui.mount({ ...pane, props: fallbackProps });
  const fallbackTree = JSON.stringify(await fallback.drawn());
  expect(fallbackTree).toContain('…');
  expect(fallbackTree).not.toContain('A'.repeat(63));
  await fallback.unmount();
});

test('long model names fit the list and remain complete in decision details', { options }, async ($, on) => {
  const service = `catalog.schema.${'model'.repeat(16)}`;
  const canonical = `canonical-${'name'.repeat(20)}`;
  const overview = [
    { ...records[0], selected_model: service, selected_model_display_name: undefined },
    { ...records[1], selected_model: service, selected_model_display_name: canonical },
  ];
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('--decision')
      ? { ...decision, decision: { ...decision.decision, decision_id: e.argv.at(-1), selected_model: service,
        selected_model_display_name: e.argv.at(-1) === 'd2' ? canonical : undefined,
        selected_model_source: e.argv.at(-1) === 'd2' ? service : undefined,
        candidates: [{ model: service }] } }
      : { v: 1, decisions: overview },
  ) } }));
  await $.command.run(command);
  for (const width of [80, 40, 12]) {
    const ui = await $.ui.mount({ ...pane, props: { ...pane.props, bodyColumns: width } });
    const tree = JSON.parse(JSON.stringify(await ui.drawn())) as {
      children: Array<{ props?: { key?: string; label?: string } }>;
    };
    for (const id of ['d1', 'd2']) {
      const label = tree.children.find(row => row.props?.key === id)?.props?.label;
      expect(label).toBeDefined();
      expect(label!.length).toBeLessThanOrEqual(width);
      if (width > 12) expect(label).toContain('…');
      await ui.press({ key: id });
      const detail = JSON.stringify(await ui.drawn());
      expect(detail).toContain(`● ${service}`);
      if (id === 'd2') expect(detail).toContain(canonical);
      else expect(detail).toContain(`"children":["${service}"]`);
      await ui.press({ key: 'back' });
    }
    await ui.unmount();
  }
  const wide = await $.ui.mount({ ...pane, props: { ...pane.props, bodyColumns: 120 } });
  const wideTree = JSON.stringify(await wide.drawn());
  expect(wideTree).toContain(service);
  expect(wideTree).toContain(canonical);
  await wide.unmount();
});

test('shows a failure for command errors and malformed JSON', { options }, async ($, on) => {
  let stdout = 'invalid json';
  const logs: string[] = [];
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('ui.log', ($, e) => { logs.push(e.text); return { value: undefined }; });
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout } }));
  const ui = await $.ui.mount(pane);
  for (const value of ['invalid json', '{"v":2,"decisions":[]}', '123']) {
    stdout = value;
    await $.command.run(command);
    expect(JSON.stringify(await ui.drawn())).toContain('Could not read Smart Router logs.');
  }
  expect(logs).toHaveLength(3);
  await ui.unmount();
});

test('drops malformed decision rows without failing the pane', { options }, async ($, on) => {
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({
    v: 1, decisions: [{ at: 'nope', preview: null, selected_model: 'x', routing_ms: 0 }, records[1]],
  }) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('1 routed prompt this session');
  expect(tree).toContain('fast');
  await ui.unmount();
});

test('reports an unplaced pane', { options }, async ($, on) => {
  let closed = 0;
  let logged = 0;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: false } }));
  on('ui.close', () => { closed++; return { value: undefined }; });
  on('ui.log', () => { logged++; return { value: undefined }; });
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records }) } }));
  expect((await $.command.run(command)).text).toBe('Could not open the Smart Router logs pane.');
  expect(closed).toBe(1);
  expect(logged).toBe(1);
});

test('missing command fails safely and unrouted launches stay inert', { options: { ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1' } }, async ($, on) => {
  let logged = 0;
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('ui.log', () => { logged++; return { value: undefined }; });
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  expect(JSON.stringify(await ui.drawn())).toContain('Could not read Smart Router logs.');
  expect(logged).toBe(1);
  await ui.unmount();
});

test('a failed read surfaces the CLI error envelope', { options }, async ($, on) => {
  let stdout: string = JSON.stringify({ v: 1, error: 'cannot read session log at /tmp/missing.jsonl' });
  let truncated = false;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', () => ({ value: { exitCode: 1, stderr: '', stdout, isStdoutTruncated: truncated } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Could not read Smart Router logs.');
  expect(tree).toContain('cannot read session log at /tmp/missing.jsonl');
  await ui.unmount();
  // A failure without a readable envelope keeps only the generic line.
  stdout = '';
  await $.command.run(command);
  const generic = await $.ui.mount(pane);
  const bare = JSON.stringify(await generic.drawn());
  expect(bare).toContain('Could not read Smart Router logs.');
  expect(bare).not.toContain('cannot read session log');
  await generic.unmount();
  // A truncated successful response is a failure too, and carries no envelope hint.
  stdout = JSON.stringify({ v: 1, decisions: records });
  truncated = true;
  await $.command.run(command);
  const truncatedPane = await $.ui.mount(pane);
  const truncatedTree = JSON.stringify(await truncatedPane.drawn());
  expect(truncatedTree).toContain('Could not read Smart Router logs.');
  expect(truncatedTree).not.toContain('older task');
  await truncatedPane.unmount();
});

test('the open pane refreshes on turn completions and new spawns, a closed one stops', { options }, async ($, on) => {
  const spawn = {
    tool_use_id: 'call', prompt: 'Inspect parser', description: 'Inspect parser',
    subagentType: 'general-purpose', parentModel: 'claude-sonnet-5',
    provider: { plugin: 'engine', tier: 'core' as const }, background: true, fork: false,
    permissionMode: 'default', parentAgentId: 'parent', cwd: '/workspace',
  };
  let reads = 0;
  let decisions: unknown[] = records;
  let open: unknown[] = [{ id: 'smart-router-logs' }];
  let pause = false;
  let resume: () => void = () => {};
  const reader = new Promise<void>((resolve) => { resume = resolve; });
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('ui.panes', () => ({ value: open }));
  on('agent.spawn', ($, e) => e.name === 'denied' ? { deny: 'Permission denied' } : { agentId: 'child', model: 'claude-sonnet-5' });
  on('turn.complete', () => ({ text: '' }));
  on('process.run', async () => {
    reads++;
    if (pause) await reader;
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions }) } };
  });
  const waitForReads = async (count: number) => {
    const deadline = Date.now() + 1000;
    while (reads < count && Date.now() < deadline) await new Promise(resolve => setTimeout(resolve, 1));
    expect(reads).toBe(count);
  };
  // No reader runs while the pane has never been opened.
  await $.turn.complete({ answer: '' });
  await $.agent.spawn(spawn);
  expect(reads).toBe(0);
  await $.command.run(command);
  expect(reads).toBe(1);
  const ui = await $.ui.mount(pane);
  expect(JSON.stringify(await ui.drawn())).toContain('older task');
  await ui.unmount();
  // Resumed and denied spawns never refresh.
  await $.agent.spawn({ ...spawn, resume: { agentId: 'child' } });
  await $.agent.spawn({ ...spawn, name: 'denied' });
  expect(reads).toBe(1);
  // A decision recorded after the pane opened shows up on the next turn completion.
  decisions = [records[1]];
  await $.turn.complete({ answer: '' });
  await waitForReads(2);
  const refreshed = await $.ui.mount(pane);
  const tree = JSON.stringify(await refreshed.drawn());
  expect(tree).toContain('1 routed prompt this session');
  expect(tree).not.toContain('older task');
  await refreshed.unmount();
  // A pending read makes parallel spawns queue exactly one rerun.
  decisions = [];
  pause = true;
  await $.agent.spawn(spawn);
  await $.agent.spawn({ ...spawn, tool_use_id: 'parallel', background: false });
  expect(reads).toBe(3);
  pause = false;
  resume();
  // Wait for the paused read and its queued rerun to finish before drawing.
  while (reads < 4) await new Promise((resolve) => setTimeout(resolve, 1));
  const queued = await $.ui.mount(pane);
  expect(JSON.stringify(await queued.drawn())).toContain('No routed subagents in this session yet.');
  await queued.unmount();
  // Once the user closes the pane, later turns and spawns run no reader.
  open = [];
  decisions = records;
  await $.agent.spawn(spawn);
  await $.turn.complete({ answer: '' });
  await $.turn.complete({ answer: '' });
  expect(reads).toBe(4);
});

test('turn completion and status cleanup do not wait for the open-pane reader', { options }, async ($, on) => {
  let pause = false;
  let paneChecks = 0;
  let processCalls = 0;
  let releaseReader: () => void = () => {};
  let signalReaderStarted: () => void = () => {};
  let signalReaderFinished: () => void = () => {};
  const reader = new Promise<void>(resolve => { releaseReader = resolve; });
  const readerStarted = new Promise<void>(resolve => { signalReaderStarted = resolve; });
  const readerFinished = new Promise<void>(resolve => { signalReaderFinished = resolve; });
  let finished = false;
  const statusBand = {
    plugin: 'ug-smart-router', component: 'AbovePrompt', surface: 'terminal', props: {},
  } as const;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.render', { component: 'AbovePrompt' }, ($, e) => $.ui.resolve(e).Text({ children: ['theirs'] }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('ui.panes', () => { paneChecks++; return { value: [{ id: pane.requestId }] }; });
  on('process.run', async () => {
    processCalls++;
    if (pause) {
      signalReaderStarted();
      await reader;
      finished = true;
      signalReaderFinished();
    }
    return { value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: records }) } };
  });
  await $.command.run(command);
  const band = await $.ui.mount(statusBand);
  expect(JSON.stringify(await band.drawn())).toContain('unity gateway smart router');
  await $.prompt.submit({ text: 'finish while refreshing logs' });
  pause = true;

  const completion = $.turn.complete({ answer: '' });
  let completedBeforeReader = false;
  const completionObserved = completion.then(() => { completedBeforeReader = true; });
  const didStart = await Promise.race([
    readerStarted.then(() => true),
    new Promise<boolean>(resolve => setTimeout(() => resolve(false), 1000)),
  ]);
  if (!didStart) {
    releaseReader();
    await completionObserved;
    throw new Error(`turn-completion refresh did not start (panes=${paneChecks}, process calls=${processCalls})`);
  }
  await new Promise(resolve => setTimeout(resolve, 10));
  try {
    if (!completedBeforeReader) throw new Error('turn completion waited for the pending log reader');
    expect(finished).toBe(false);
    expect(JSON.stringify(await band.drawn())).not.toContain('unity gateway smart router');
  } finally {
    releaseReader();
  }
  await completionObserved;
  await readerFinished;
  expect(finished).toBe(true);
  await band.unmount();
});

test('unrouted launch declines logs and usage includes logs', { options: { ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' } }, async ($) => {
  expect((await $.command.run(command)).text).toContain('was not enabled');
  expect((await $.command.run({ command: 'smart-router', args: 'wrong' })).text).toBe('Usage: /smart-router on|off|logs|usage');
});

test('a UG route agent type is not shown as the prompt label', { options }, async ($, on) => {
  const routed = JSON.stringify({ ...decision, decision: { ...decision.decision,
    original: { model: null, subagent_type: 'ug-smart-router:ucode-route-claude-haiku-5-5-009ef3ad' } } });
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '',
    stdout: e.argv.includes('--decision') ? routed : JSON.stringify({ v: 1, decisions: records }) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Prompt preview');
  expect(tree).not.toContain('Agent type: ');
  expect(tree).not.toContain('ucode-route-');
  await ui.unmount();
});

for (const [routingDisabled, row] of [[true, ROUTE_VALIDATION_ROW], [false, ROUTE_VALIDATION_ON_ROW]] as const) {
  test(`a route validation row with routing_disabled ${routingDisabled} names the routing state`, { options }, async ($, on) => {
    on('session.id', () => ({ value: 'session-one' }));
    on('ui.open', () => ({ value: { isPlaced: true } }));
    on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify({ v: 1, decisions: [], route_validations: [{ ...validation, routing_disabled: routingDisabled }] }) } }));
    await $.command.run(command);
    const ui = await $.ui.mount(pane);
    const shown = row.length > 70 ? `${row.slice(0, 69)}…` : row;
    expect(JSON.stringify(await ui.drawn())).toContain(`"label":"  2m ago  ${shown}"`);
    await ui.unmount();
  });
}

test('optional effort is validated independently of the routing detail', { options }, async ($, on) => {
  let effort: unknown = { invalid: true };
  on('ui.log', () => ({ value: undefined }));
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('env.get', () => ({ value: '/labels' }));
  on('fs.exists', () => ({ value: true }));
  on('fs.read', () => ({ value: JSON.stringify({ session_id: 'session-one', tool_use_id: 't1', effort: 'high', routed: true }) }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('--decision') ? { ...decision, decision: { ...decision.decision, effort } } : { v: 1, decisions: records },
  ) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  let tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Recorded prompt preview');
  // The malformed proposal is dropped; the receipt still names the launched level.
  expect(tree).not.toContain('Selected Effort:');
  expect(tree).toContain('"children":["high"]');
  await ui.press({ key: 'back' });
  effort = 'turbo';
  await ui.press({ key: 'd1' });
  tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Recorded prompt preview');
  expect(tree).not.toContain('Selected Effort:');
  expect(tree).not.toContain('turbo');
  expect(tree).toContain('"children":["high"]');
  await ui.unmount();
});

test('decision detail reports the routed effort requested on the spawn', { options }, async ($, on) => {
  const receipts: any[] = [];
  on('env.get', ($, e) => ({ value: e.name === 'UCODE_AGENT_LABELS_DIR' ? '/labels' : undefined }));
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', () => ({ agentId: 'child', model: 'gpt-6-2-sol[1m]' }));
  on('fs.write', ($, e) => { receipts.push(e); return { value: undefined }; });
  on('ui.log', () => ({ value: undefined }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('route-subagent-mod')
      ? { model: 'gpt-6-2-sol[1m]', rationale: 'Task', effort: 'high' }
      : e.argv.includes('--decision') ? { ...decision, decision: { ...decision.decision, effort: 'max' } }
      : { v: 1, decisions: records },
  ) } }));
  await $.tool.call({ tool: 'Agent', tool_use_id: 't1', prompt: 'Task', description: 'Task', subagent_type: 'Explore' });
  await $.agent.spawn({
    tool_use_id: 't1', prompt: 'Task', description: 'Task', subagentType: 'Explore', parentModel: 'gpt-6-2-sol[1m]',
    provider: { plugin: 'engine', tier: 'core' }, background: false, fork: false,
    permissionMode: 'default', parentAgentId: 'main', cwd: '/workspace', effort: 'low',
  });
  // The mocked record's gated `high` replaces the native `low`, and the detail renders
  // the level the spawn carried beside the launched model.
  expect(receipts.some(r => r.path === '/labels/session-one/effort-t1.json' && JSON.parse(r.text).effort === 'high' && JSON.parse(r.text).routed === true)).toBe(true);
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  // The proposal is labeled beside the selection and the receipt's level beside the launch.
  expect(tree).toContain('Selected Effort:');
  expect(tree).toContain('"children":["max"]');
  expect(tree).toContain('Launched Effort:');
  expect(tree).toContain('"children":["high"]');
  expect(tree).not.toContain('"children":["low"]');
  await ui.unmount();
});

test('decision detail uses a saved spawn effort after session restore', { options }, async ($, on) => {
  let routed = false;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('env.get', ($, e) => ({ value: e.name === 'UCODE_AGENT_LABELS_DIR' ? '/labels' : undefined }));
  on('fs.exists', ($, e) => ({ value: e.path === '/labels/session-one/effort-t1.json' }));
  on('fs.read', ($, e) => ({ value: e.path === '/labels/session-one/effort-t1.json'
    ? JSON.stringify({ session_id: 'session-one', tool_use_id: 't1', effort: 'low', routed }) : '' }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('--decision') ? { ...decision, decision: { ...decision.decision, effort: 'high' } } : { v: 1, decisions: records },
  ) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Selected Effort:');
  expect(tree).toContain('"children":["high"]');
  expect(tree).toContain('Launched Effort:');
  expect(tree).toContain('"children":["low"]');
  await ui.press({ key: 'back' });
  routed = true;
  await ui.press({ key: 'd1' });
  const routedTree = JSON.stringify(await ui.drawn());
  expect(routedTree).toContain('Selected Effort:');
  expect(routedTree).toContain('"children":["high"]');
  expect(routedTree).toContain('Launched Effort:');
  expect(routedTree).toContain('"children":["low"]');
  await ui.unmount();
});

test('a proposed effort without a spawn receipt is not shown as launched', { options }, async ($, on) => {
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('env.get', () => ({ value: undefined }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('--decision') ? { ...decision, decision: { ...decision.decision, effort: 'high' } } : { v: 1, decisions: records },
  ) } }));
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Recorded prompt preview');
  expect(tree).toContain('Selected Effort:');
  expect(tree).not.toContain('Launched Effort:');
  await ui.unmount();
});

test('a receipt from another session cannot supply a decision effort', { options }, async ($, on) => {
  let sessionId = 'session-one';
  on('session.id', () => ({ value: sessionId }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', () => ({ agentId: 'child', model: 'claude-sonnet' }));
  on('env.get', () => ({ value: '/labels' }));
  on('fs.write', () => ({ value: undefined }));
  on('fs.exists', () => ({ value: true }));
  on('fs.read', () => ({ value: JSON.stringify({ session_id: 'session-one', tool_use_id: 't1', effort: 'low', routed: true }) }));
  on('ui.log', () => ({ value: undefined }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('route-subagent-mod') ? { model: 'system.ai.claude-sonnet', rationale: 'Task', effort: 'high' }
      : e.argv.includes('--decision') ? { ...decision, decision: { ...decision.decision, session_id: sessionId, effort: 'high' } }
      : { v: 1, decisions: records },
  ) } }));
  await $.tool.call({ tool: 'Agent', tool_use_id: 't1', prompt: 'Task', description: 'Task', subagent_type: 'Explore' });
  await $.agent.spawn({
    tool_use_id: 't1', prompt: 'Task', description: 'Task', subagentType: 'Explore', parentModel: 'claude-opus',
    provider: { plugin: 'engine', tier: 'core' }, background: false, fork: false,
    permissionMode: 'default', parentAgentId: 'main', cwd: '/workspace', effort: 'low',
  });
  sessionId = 'session-two';
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Recorded prompt preview');
  expect(tree).toContain('Selected Effort:');
  expect(tree).not.toContain('Launched Effort:');
  await ui.unmount();
});

test('explicit call effort without a routed override is not shown as routed', { options }, async ($, on) => {
  let spawned: any;
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('tool.call', () => ({ result: 'ok' }));
  on('agent.spawn', ($, e) => { spawned = e; return { agentId: 'child', model: e.model }; });
  on('env.get', () => ({ value: undefined }));
  on('ui.log', () => ({ value: undefined }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
    e.argv.includes('route-subagent-mod') ? { model: 'system.ai.claude-sonnet-5', rationale: 'Task', effort: 'high' }
      : e.argv.includes('--decision') ? { ...decision, decision: { ...decision.decision, effort: 'high' } }
      : { v: 1, decisions: records },
  ) } }));
  await $.tool.call({ tool: 'Agent', tool_use_id: 't1', prompt: 'Task', description: 'Task', subagent_type: 'Explore', effort: 'low' });
  await $.agent.spawn({
    tool_use_id: 't1', prompt: 'Task', description: 'Task', subagentType: 'Explore', parentModel: 'system.ai.claude-sonnet-5',
    provider: { plugin: 'engine', tier: 'core' }, background: false, fork: false,
    permissionMode: 'default', parentAgentId: 'main', cwd: '/workspace', effort: 'low',
  });
  expect(spawned.effort).toBe('low');
  await $.command.run(command);
  const ui = await $.ui.mount(pane);
  await ui.press({ key: 'd1' });
  const tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('Recorded prompt preview');
  expect(tree).toContain('Selected Effort:');
  expect(tree).not.toContain('Launched Effort:');
  await ui.unmount();
});
