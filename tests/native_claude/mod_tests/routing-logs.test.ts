import { expect, test } from 'claude-code/testing';
import {
  AUTO_RETRY_HINT, ROUTE_VALIDATION_FAILED_REASON, ROUTE_VALIDATION_FAILED_ROW, ROUTE_VALIDATION_ON_ROW, ROUTE_VALIDATION_ROW, fit, fitStart, modelId,
  modelLabels, modelReason, routeValidationReason,
} from '../hooks/routing-logs.ts';
import { modelLabel } from '../hooks/subagent-routing.ts';

const options = { ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1', logsCommand: ['/bin/ug', 'smart-router-logs'] };
const pane = {
  plugin: 'ug-smart-router', component: 'Pane', requestId: 'smart-router-logs', surface: 'terminal',
  props: { title: 'Smart Router logs', isFocused: true, bodyColumns: 80, placement: 'dock', scroll: { offset: 0, bodyRows: 20 }, view: {} },
} as const;
const command = { command: 'smart-router', args: 'logs' };
const now = Date.now() / 1000;
const records = [
  { decision_id: 'd1', at: now - 2 * 3600, preview: 'older task', selected_model: 'system.ai.claude-sonnet', routing_ms: 1400 },
  { decision_id: 'd2', at: now - 5, preview: null, selected_model: 'databricks-fast', routing_ms: 250 },
];
const decision = {
  v: 1,
  decision: {
    v: 1, type: 'decision', decision_id: 'd1', at: 1000, harness: 'claude', kind: 'subagent',
    session_id: 'session-one', tool_use_id: 't1',
    prompt: { preview: 'Recorded prompt preview', sha256: 'a'.repeat(64), length: 23 },
    original: { model: null, subagent_type: 'Explore' },
    selected_model: 'system.ai.claude-sonnet', requested_model: 'system.ai.claude-opus',
    candidates: [
      { model: 'system.ai.claude-sonnet', harness: 'claude' },
      { model: 'system.ai.glm-5', harness: 'claude' },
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
  // The model column shows a readable label, not the routing ID.
  expect(tree).toContain('Claude Sonnet');
  expect(tree).toContain('Fast');
  expect(tree).not.toContain('1.4s');
  expect(tree).not.toContain('0.3s');
  // Rows are pressable Buttons labeled with the age, the preview, and the short model.
  expect(tree).toContain('"type":"Button"');
  // Each row fills bodyColumns exactly, so the model name is right-aligned.
  expect(tree).toContain(`"key":"d2","label":"just now  ${'(prompt not recorded)'.padEnd(80 - 'Fast'.length - 12)}  Fast"`);
  expect(tree).toContain(`"key":"d1","label":"  2h ago  ${'older task'.padEnd(80 - 'Claude Sonnet'.length - 12)}  Claude Sonnet"`);
  await $.command.run(command);
  expect(JSON.stringify(await ui.drawn())).toContain('No routed subagents in this session yet.');
  expect(count).toBe(2);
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
  // Each model shows its readable label, its ID dim beside it when that adds anything, and
  // an ineligible model's reason dim beneath it.
  expect(tree).toContain('"props":{"color":"green"},"children":["✓ Claude Sonnet"]');
  expect(tree).toContain('"children":["✗ Claude Haiku 4.5"]');
  expect(tree).toContain('"props":{"dimColor":true},"children":["claude-haiku-4-5"]');
  expect(tree.indexOf('✗ Claude Haiku 4.5')).toBeLessThan(tree.indexOf('Not available in Smart Router'));
  // A reason with no text adds no line.
  expect(tree.indexOf('"✗ GPT X"')).toBeLessThan(tree.indexOf('"✗ Custom"'));
  expect(tree.slice(tree.indexOf('"✗ GPT X"'), tree.indexOf('"✗ Custom"'))).not.toContain('paddingLeft');
  expect(tree).toContain('"props":{"dimColor":true},"children":["main.custom"]');
  expect(tree.indexOf('✗ Custom')).toBeLessThan(tree.indexOf('Not eligible for routing'));
  expect(tree).not.toContain('"children":["claude-sonnet"]');
  expect(tree.indexOf('Supported models')).toBeLessThan(tree.indexOf('· GLM 5'));
  await ui.press({ key: 'back' });
  expect(JSON.stringify(await ui.drawn())).toContain('"key":"c1"');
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

test('pressing a row fetches the decision and Back returns to the list', { options }, async ($, on) => {
  const runs: string[][] = [];
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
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
  // Labels are dim and sit in one fixed-width column ('Prompt preview: ' is the
  // longest label; the width is its length plus a one-space gutter) that never
  // shrinks, and each value fills the rest of the row so values align.
  expect(tree).toContain('"props":{"dimColor":true},"children":["Prompt preview: "]');
  expect(tree).toContain('"props":{"dimColor":true},"children":["Agent type: "]');
  expect(tree).toContain('"props":{"width":17,"flexShrink":0}');
  expect(tree).toContain('"props":{"flexGrow":1}');
  expect(tree.indexOf('Prompt preview: ')).toBeLessThan(tree.indexOf('Agent type: '));
  expect(tree).not.toContain('SHA-256');
  expect(tree).not.toContain('Full prompt is not stored.');
  // The routing outcome is labeled lines in order, then the routed model and the alternatives.
  expect(tree).not.toContain('Selected: ');
  expect(tree.indexOf('Agent type: ')).toBeLessThan(tree.indexOf('Routing Time: '));
  expect(tree.indexOf('0.8s')).toBeLessThan(tree.indexOf('Rationale: '));
  expect(tree.indexOf('Rationale: ')).toBeLessThan(tree.indexOf('Because it is a search.'));
  expect(tree).toContain('"props":{"dimColor":true},"children":["Routing Time: "]');
  expect(tree).toContain('"props":{"dimColor":true},"children":["Rationale: "]');
  // The record's requested model differs from the selection, yet no Requested line is shown.
  expect(tree).not.toContain('Requested:');
  expect(tree).toContain('Because it is a search.');
  expect(tree).toContain('"props":{"bold":true},"children":["Routed to"]');
  expect(tree).toContain('"props":{"color":"green","bold":true},"children":["● Claude Sonnet"]');
  expect(tree).toContain('"props":{"bold":true},"children":["Other candidates (1)"]');
  expect(tree).toContain('"children":["○ GLM 5"]');
  expect(tree.indexOf('Rationale: ')).toBeLessThan(tree.indexOf('Routed to'));
  expect(tree.indexOf('● Claude Sonnet')).toBeLessThan(tree.indexOf('Other candidates (1)'));
  expect(tree.indexOf('Other candidates (1)')).toBeLessThan(tree.indexOf('○ GLM 5'));
  // The routed model is not repeated among the alternatives.
  expect(tree).not.toContain('○ Claude Sonnet');
  await ui.press({ key: 'back' });
  expect(JSON.stringify(await ui.drawn())).toContain('2 routed prompts this session');
  await ui.press({ key: 'd1' });
  await $.command.run(command);
  expect(JSON.stringify(await ui.drawn())).toContain('2 routed prompts this session');
  await ui.unmount();
});

test('the decision detail compares only validated candidates and reveals estimates on request', { options }, async ($, on) => {
  const runs: (readonly string[])[] = [];
  const explained = { ...decision, decision: { ...decision.decision, explanation } };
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
    const rendered = JSON.stringify(tree);
    expect(rendered).toContain('"props":{"color":"green","bold":true},"children":["● Claude Sonnet"]');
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
  expect(tree).toContain('Fast');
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
  expect((await $.command.run({ command: 'smart-router', args: 'wrong' })).text).toBe('Usage: /smart-router on|off|logs');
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

// Every string the pane draws, so a test can check that none is wider than the pane.
const drawnStrings = (node: unknown): string[] => {
  if (typeof node === 'string') return [node];
  if (!node || typeof node !== 'object') return [];
  const { props, children } = node as { props?: { label?: unknown }; children?: unknown[] };
  return [...(typeof props?.label === 'string' ? [props.label] : []), ...(children ?? []).flatMap(drawnStrings)];
};

test('model labels read like the Desktop picker and IDs drop the gateway wrapper', () => {
  expect(modelLabel('anthropic-aigw-77df06ea-system.ai.glm-5-3-flash')).toBe('GLM 5.3 Flash');
  expect(modelLabel('system.ai.claude-haiku-4-5')).toBe('Claude Haiku 4.5');
  expect(modelLabel('anthropic.claude-sonnet-4-5-20250929-v1:0')).toBe('Claude Sonnet 4.5');
  // Bedrock inference-profile IDs are routable Claude models, labeled like Python does, however deeply nested.
  expect(modelLabel('us.anthropic.claude-sonnet-4-5-20250929-v1:0')).toBe('Claude Sonnet 4.5');
  expect(modelLabel('global.anthropic.claude-opus-4-8')).toBe('Claude Opus 4.8');
  expect(modelLabel('anthropic-aigw-77df06ea-global.anthropic.claude-opus-4-8')).toBe('Claude Opus 4.8');
  expect(modelLabel('main.default.bedrock-mps.us.anthropic.claude-sonnet-4-5-20250929-v1:0')).toBe('Claude Sonnet 4.5');
  // Only Claude models under an anthropic schema are exempt; another model there is a custom service.
  expect(modelLabel('main.anthropic.custom-model')).toBe('main.anthropic.custom-model');
  expect(modelLabel('anthropic-aigw-c442a48-system.ai.databricks-gpt-5-5[1m]')).toBe('GPT 5.5');
  expect(modelLabel('system.ai.kimi-k3-1-pro')).toBe('Kimi K3.1 Pro');
  // Parity with Python's model_picker_label(claude_model_name(...)): provider prefixes drop and
  // a letter after a digit is capitalized, as str.title does.
  expect(modelLabel('databricks-deepseek-r1')).toBe('DeepSeek R1');
  expect(modelLabel('openai/gpt-5')).toBe('GPT 5');
  expect(modelLabel('anthropic/claude-opus-4-6')).toBe('Claude Opus 4.6');
  expect(modelLabel('openai/gpt-4o-mini')).toBe('GPT 4O Mini');
  expect(modelLabel('system.ai.gpt-oss-120b')).toBe('GPT Oss 120B');
  // A custom catalog.schema.name service keeps its full name, as in Claude Desktop, so it never
  // reads like the hosted model it is named after; a dotted version doesn't change that.
  expect(modelLabel('main.default.claude-sonnet-4-5')).toBe('main.default.claude-sonnet-4-5');
  expect(modelLabel('anthropic-aigw-77df06ea-main.default.claude-sonnet-4-5[1m]')).toBe('main.default.claude-sonnet-4-5[1m]');
  expect(modelLabel('main.default.claude-sonnet-4.5')).toBe('main.default.claude-sonnet-4.5');
  expect(modelLabel('system.ai.claude-sonnet-4-5')).toBe('Claude Sonnet 4.5');
  expect(modelId('anthropic-aigw-77df06ea-system.ai.glm-5-3-flash')).toBe('glm-5-3-flash');
  expect(modelId('main.default.acme.model-b[1m]')).toBe('main.default.acme.model-b[1m]');
  // Distinct IDs that share a label show their IDs, so they never look alike.
  expect([...modelLabels(['system.ai.claude-sonnet-4-5', 'anthropic.claude-sonnet-4-5', 'system.ai.glm-5']).values()])
    .toEqual(['claude-sonnet-4-5', 'anthropic.claude-sonnet-4-5', 'GLM 5']);
  // A custom service beside the hosted model it is named after: both stay distinguishable.
  expect([...modelLabels(['system.ai.claude-sonnet-4-5', 'main.default.claude-sonnet-4-5']).values()])
    .toEqual(['Claude Sonnet 4.5', 'main.default.claude-sonnet-4-5']);
  // The same model behind the gateway wrapper is one model, so it keeps its label.
  expect([...modelLabels(['system.ai.glm-5', 'anthropic-aigw-77df06ea-system.ai.glm-5']).values()]).toEqual(['GLM 5', 'GLM 5']);
  expect(fit('abcdef', 6)).toBe('abcdef');
  expect(fit('abcdef', 4)).toBe('abc…');
  expect(fit('abcdef', 0)).toBe('');
  expect(fitStart('main.default.model', 8)).toBe('…t.model');
  expect(fitStart('abc', 3)).toBe('abc');
});

const gatewayDecision = {
  v: 1,
  decision: {
    ...decision.decision,
    prompt: { ...decision.decision.prompt, preview: 'Compute 1+1 and report the result' },
    original: { model: null, subagent_type: 'general-purpose' },
    selected_model: 'anthropic-aigw-77df06ea-system.ai.glm-5-3-flash',
    candidates: [
      { model: 'anthropic-aigw-77df06ea-system.ai.claude-sonnet-4-5', harness: 'claude' },
      { model: 'anthropic-aigw-77df06ea-system.ai.glm-5-3-flash', harness: 'claude' },
      { model: 'anthropic-aigw-77df06ea-main.default.a-very-long-custom-model-name-for-acme-research', harness: 'claude' },
    ],
    rationale: 'Simple arithmetic needs no frontier model.',
    explanation: {
      selected_model: 'glm-5-3-flash', session_id: 'session-one', tool_use_id: 't1',
      summary: 'GLM 5.3 Flash handles this trivial task at the lowest cost.', task_understanding: [],
      models: [
        { id: 'glm-5-3-flash', name: 'GLM 5.3 Flash', selected: true, considered: true,
          reason: 'Cheapest model that reliably handles arithmetic.' },
        { id: 'claude-sonnet-4-5', name: 'Claude Sonnet 4.5', selected: false, considered: true,
          reason: 'Stronger than this task needs, at a higher cost.' },
        { id: 'main.default.a-very-long-custom-model-name-for-acme-research', name: 'Acme', selected: false,
          considered: false, reason: 'Not considered for general tasks.' },
      ],
    },
  },
};
const gatewayRows = [{
  decision_id: 'd1', at: now - 5, preview: 'Compute 1+1 and report the result',
  selected_model: 'anthropic-aigw-77df06ea-system.ai.glm-5-3-flash', routing_ms: 840,
}];

for (const columns of [100, 80, 60, 40]) {
  test(`gateway-routed decisions show readable labels within ${columns} columns`, { options }, async ($, on) => {
    on('session.id', () => ({ value: 'session-one' }));
    on('ui.open', () => ({ value: { isPlaced: true } }));
    on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(
      e.argv.includes('--decision') ? gatewayDecision : { v: 1, decisions: gatewayRows },
    ) } }));
    await $.command.run(command);
    const ui = await $.ui.mount({ ...pane, props: { ...pane.props, bodyColumns: columns } });
    let drawn = await ui.drawn();
    let tree = JSON.stringify(drawn);
    expect(tree).not.toContain('anthropic-aigw');
    expect(tree).not.toContain('system.ai.');
    // The list row fills the pane exactly, with the label at its right edge and the preview kept readable.
    const row = drawnStrings(drawn).find((text) => text.startsWith('just now'))!;
    expect(row.length).toBe(columns);
    expect(row.endsWith('  GLM 5.3 Flash')).toBe(true);
    expect(row).toContain(columns >= 60 ? 'Compute 1+1 and report the result' : 'Compute 1+1');

    await ui.press({ key: 'd1' });
    drawn = await ui.drawn();
    tree = JSON.stringify(drawn);
    expect(tree).not.toContain('anthropic-aigw');
    expect(tree).not.toContain('system.ai.');
    // Each model line, its label plus the ID beside it, fits on one row; values and reasons wrap in their own boxes.
    const strings = drawnStrings(drawn);
    for (const [index, text] of strings.entries()) {
      if (!/^[●○] /.test(text)) continue;
      const id = strings[index + 1] && /^[a-z]/.test(strings[index + 1]) ? strings[index + 1] : '';
      expect(text.length + (id ? id.length + 2 : 0)).toBeLessThanOrEqual(columns);
    }
    // The routed model leads, green and bold, with its reason beneath; alternatives follow with theirs.
    const routed = tree.indexOf('"children":["● GLM 5.3 Flash"]');
    expect(routed).toBeGreaterThan(tree.indexOf('Routed to'));
    expect(tree).toContain('"props":{"color":"green","bold":true},"children":["● GLM 5.3 Flash"]');
    expect(tree.indexOf('Cheapest model that reliably handles arithmetic.')).toBeGreaterThan(routed);
    expect(tree.indexOf('Other candidates (2)')).toBeGreaterThan(tree.indexOf('Cheapest model'));
    expect(tree.indexOf('○ Claude Sonnet 4.5')).toBeGreaterThan(tree.indexOf('Other candidates (2)'));
    expect(tree.indexOf('Stronger than this task needs')).toBeGreaterThan(tree.indexOf('○ Claude Sonnet 4.5'));
    // A custom catalog service shows its full name, cut to the row, and no repeated ID beside it.
    expect(tree).toContain('○ main.default.a-very-long-custom-model-name-for-acme-research'.slice(0, columns - 1));
    expect(tree).not.toContain('"props":{"dimColor":true},"children":["main.default');
    // The explanation opens with its summary rather than naming the routed model again.
    expect(tree).not.toContain('Chosen:');
    expect(tree.indexOf('Routing explanation')).toBeGreaterThan(tree.indexOf('Not considered for general tasks.'));
    // The routing ID sits dim at the right when the pane has room for it, cut to fit.
    if (columns >= 48) {
      expect(tree).toContain('"props":{"dimColor":true},"children":["glm-5-3-flash"]');
    } else {
      expect(tree).not.toContain('"children":["glm-5-3-flash"]');
    }
    await ui.unmount();
  });
}

test('a custom service named after a hosted model keeps its full name in the list and the detail', { options }, async ($, on) => {
  const custom = 'anthropic-aigw-77df06ea-main.default.claude-sonnet-4-5';
  const hosted = 'anthropic-aigw-77df06ea-system.ai.claude-sonnet-4-5';
  on('session.id', () => ({ value: 'session-one' }));
  on('ui.open', () => ({ value: { isPlaced: true } }));
  on('process.run', ($, e) => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(e.argv.includes('--decision')
    ? { v: 1, decision: { ...decision.decision, selected_model: custom,
      candidates: [{ model: hosted, harness: 'claude' }, { model: custom, harness: 'claude' }] } }
    : { v: 1, decisions: [{ ...gatewayRows[0], selected_model: custom }] }) } }));
  await $.command.run(command);
  // Narrow enough that the detail hides IDs, so only the label tells the two models apart.
  const ui = await $.ui.mount({ ...pane, props: { ...pane.props, bodyColumns: 44 } });
  let tree = JSON.stringify(await ui.drawn());
  expect(tree).not.toContain('Claude Sonnet 4.5');
  // The list cuts a long custom name from the start, keeping the model's own name.
  // At 44 columns the model column is 14 wide.
  expect(tree).toContain(`  ${fitStart('main.default.claude-sonnet-4-5', 14)}"`);
  expect(fitStart('main.default.claude-sonnet-4-5', 14)).toBe('…de-sonnet-4-5');
  await ui.press({ key: 'd1' });
  tree = JSON.stringify(await ui.drawn());
  expect(tree).toContain('"props":{"color":"green","bold":true},"children":["● main.default.claude-sonnet-4-5"]');
  expect(tree).toContain('"children":["○ Claude Sonnet 4.5"]');
  await ui.unmount();
});
