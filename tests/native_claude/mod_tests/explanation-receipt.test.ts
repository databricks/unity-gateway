import { expect, test } from 'claude-code/testing';
import { decisionId, routeResponse } from './explanation-fixture.ts';

test('parent receives the real routed explanation and private decision pointer', {
  options: { ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '0' },
}, async ($, on) => {
  on('session.id', () => ({ value: 'fixture-session' }));
  on('process.run', () => ({ value: { exitCode: 0, stderr: '', stdout: JSON.stringify(routeResponse) } }));
  on('agent.spawn', () => ({ agentId: 'child', model: 'model-b' }));
  on('fs.write', () => ({ value: undefined }));
  let finish: (result: any) => void = () => {};
  let started: () => void = () => {};
  const ready = new Promise<void>(resolve => { started = resolve; });
  on('tool.call', () => new Promise(resolve => { finish = resolve; started(); }));
  const waiting = $.tool.call({ tool: 'Agent', tool_use_id: 'fixture-call',
    prompt: 'Inspect the parser', description: 'Inspect parser', subagent_type: 'Explore' });
  await ready;
  await $.agent.spawn({ tool_use_id: 'fixture-call', prompt: 'Inspect the parser',
    description: 'Inspect parser', subagentType: 'Explore', parentModel: 'parent',
    provider: { plugin: 'engine', tier: 'core' }, background: false, fork: false,
    permissionMode: 'default', cwd: '/workspace' });
  finish({ result: { agentId: 'child' } });
  const result = await waiting;
  const context = (result.context ?? []).join('\n');
  expect(context).toContain('Chosen by a refinement rule.');
  expect(context).toContain(decisionId);
  expect(context).toContain('do not compare');
  expect(context).not.toContain('Private model detail');
});
