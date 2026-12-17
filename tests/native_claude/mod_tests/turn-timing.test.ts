import { expect, test } from 'claude-code/testing';

for (const agentId of [undefined, 'helper-a']) {
  test(`native step timing covers ${agentId ?? 'root'} completion without logging content`, async ($, on) => {
    let now = 10_000;
    const logs: string[] = [];
    on('clock.now', () => ({ value: now }));
    on('ui.log', ($, e) => {
      if (e.text.includes('smart_router_step_timing')) expect(e.to).toBe('debug');
      logs.push(e.text);
      return { value: undefined };
    });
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

test('a completed step does not wait for the ending clock read', async ($, on) => {
  let reads = 0;
  let release!: () => void;
  const blocked = new Promise<void>(resolve => { release = resolve; });
  on('clock.now', async () => {
    if (++reads === 2) await blocked;
    return { value: 10_000 };
  });
  on('ui.log', () => ({ value: undefined }));
  on('turn.step', async function* ($, e) {
    yield { kind: 'text' as const, index: 0, text: 'reply' };
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [] };
  });
  const step = $.turn.step({ turnId: 'turn-c', index: 0, messageCount: 1, model: 'native-model' });
  await step.next();
  let timer!: ReturnType<typeof setTimeout>;
  try {
    const result = await Promise.race([
      step.next().then(() => 'completed'),
      new Promise<string>(resolve => { timer = setTimeout(() => resolve('blocked'), 1000); }),
    ]);
    expect(result).toBe('completed');
  } finally {
    clearTimeout(timer);
    release();
  }
});

for (const mode of ['closed', 'thrown'] as const) {
  test(`a ${mode} step logs incomplete without reading the clock again`, async ($, on) => {
    let reads = 0;
    const logs: Array<{ text: string; to: unknown }> = [];
    on('clock.now', () => { reads++; return { value: 10_000 }; });
    on('ui.log', ($, e) => { logs.push({ text: e.text, to: e.to }); return { value: undefined }; });
    on('turn.step', async function* () {
      yield { kind: 'text' as const, index: 0, text: 'private response' };
      throw new Error('step failed');
    });
    const step = $.turn.step({ turnId: 'turn-b', index: 2, messageCount: 1, model: 'native-model' });
    await step.next();
    if (mode === 'closed') {
      await step.return(undefined);
    } else {
      let failed = false;
      try { await step.next(); } catch { failed = true; }
      expect(failed).toBe(true);
    }
    expect(reads).toBe(1);
    const records = logs.filter(log => log.text.includes('smart_router_step_timing'));
    expect(records).toHaveLength(1);
    expect(records[0].to).toBe('debug');
    expect(JSON.parse(records[0].text)).toEqual({
      event: 'smart_router_step_timing', turn_id: 'turn-b', agent_id: 'main',
      step_index: 2, outcome: 'incomplete',
    });
  });
}
