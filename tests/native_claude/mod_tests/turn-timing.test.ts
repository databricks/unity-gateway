import { expect, test } from 'claude-code/testing';

for (const agentId of [undefined, 'helper-a']) {
  test(`native step timing covers ${agentId ?? 'root'} completion without logging content`, async ($, on) => {
    let now = 10_000;
    const logs: string[] = [];
    on('clock.now', () => ({ value: now }));
    on('ui.log', ($, e) => { logs.push(e.text); return { value: undefined }; });
    on('turn.step', async function* ($, e) {
      yield { kind: 'text' as const, index: 0, text: 'private response' };
      now += 8000;
      return { turnId: e.turnId, index: e.index, answer: 'private answer', toolUses: [] };
    });
    const step = $.turn.step({ turnId: 'turn-a', agentId, index: 3, messageCount: 1, model: 'native-model' });
    expect((await step.next()).value).toMatchObject({ text: 'private response' });
    expect((await step.next()).value).toMatchObject({ answer: 'private answer' });
    const records = logs.filter(line => line.includes('smart_router_step_timing')).map(line => JSON.parse(line));
    expect(records).toEqual([{
      event: 'smart_router_step_timing', turn_id: 'turn-a', agent_id: agentId ?? 'main',
      step_index: 3, duration_ms: 8000, outcome: 'completed',
    }]);
    expect(logs.join('\n')).not.toContain('private');
  });
}
