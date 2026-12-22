import type {On} from 'claude-code';
import {expect, test} from 'claude-code/testing';

const input = {prompt: 'Read invoice.txt', description: 'Read invoice', subagent_type: 'general-purpose', model: 'sonnet'};
const spawn = (id: string) => ({tool_use_id: id, prompt: input.prompt, description: input.description,
  subagentType: input.subagent_type, parentModel: 'parent-model', provider: {plugin: 'engine', tier: 'core' as const},
  background: false, fork: false, name: 'native-name', permissionMode: 'default' as const, cwd: '/workspace'});

test('native smart-router skill toggles this session without forwarding to inference', async ($, on) => {
  let enabled = true;
  const actions: string[] = [];
  const env: Record<string, string> = {};
  on('session.id', () => ({value: 'session-one'}));
  on('fs.read', () => ({value: '{"routeCommand":["/runtime/python","-m","ucode.cli","cowork-router-hook"]}'}));
  on('env.set', ($, e) => {env[e.name] = e.value; return {value: undefined};});
  on('process.run', ($, e) => {
    const payload = JSON.parse(e.init.stdin);
    expect(payload.hook_event_name).toBe('NativeControl');
    expect(payload.session_id).toBe('session-one');
    actions.push(payload.action);
    if (payload.action !== 'status') enabled = payload.action === 'on';
    return {value: {exitCode: 0, stderr: '', stdout: JSON.stringify({enabled,
      controls_path: '/session/one.cowork.json', router_name: 'task_v3', text: `Smart Router is ${enabled ? 'on' : 'off'}`})}};
  });
  for (const action of ['off', 'on', 'off']) {
    const result = await $.command.run({command: 'smart-router', args: action});
    expect(result.text).toBe(`Smart Router is ${action}`);
    expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe(action === 'on' ? '1' : '0');
    expect(env.UCODE_SESSION_ENV_FILE).toBe('/session/one.cowork.json');
    expect(env.SMART_ROUTER_NAME).toBe('task_v3');
  }
  expect((await $.command.run({command: 'smart-router', args: 'off because reasons'})).text).toContain('Usage:');
  expect(actions).toEqual(['off', 'on', 'off']);
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBeUndefined();
});

test('logs use the local Cowork reader and native command output without inference', async ($, on) => {
  const runs: string[][] = [];
  let response: any = {exitCode: 0, stderr: '', stdout: '| ID | Model |\n| --- | --- |\n| abcd1234 | sonnet |\n'};
  on('session.id', () => ({value: 'session-one'}));
  on('fs.read', () => ({value: '{"logsCommand":["/runtime/python","-m","ucode.cli","smart-router-logs","--harness","cowork"]}'}));
  on('process.run', ($, e) => {
    runs.push(e.argv);
    if (response instanceof Error) throw response;
    return {value: response};
  });
  const list = await $.command.run({command: 'smart-router', args: 'logs'});
  expect(list.text).toBe('| ID | Model |\n| --- | --- |\n| abcd1234 | sonnet |');
  await $.command.run({command: 'smart-router', args: 'logs --id abcd1234'});
  expect(runs).toEqual([
    ['/runtime/python', '-m', 'ucode.cli', 'smart-router-logs', '--harness', 'cowork', '--session', 'session-one', '--format', 'markdown'],
    ['/runtime/python', '-m', 'ucode.cli', 'smart-router-logs', '--harness', 'cowork', '--session', 'session-one', '--format', 'markdown', '--decision', 'abcd1234'],
  ]);
  expect((await $.command.run({command: 'smart-router', args: 'logs --id invalid; command'})).text).toContain('Usage:');
  expect(runs.length).toBe(2);
  response = {exitCode: 1, stderr: '', stdout: 'error: decision not found\n'};
  expect((await $.command.run({command: 'smart-router', args: 'logs --id ffff'})).text).toBe('error: decision not found');
  for (const failure of [
    {exitCode: 1, stderr: 'Reader crashed', stdout: ''},
    {exitCode: 0, stderr: '', stdout: 'partial output', isStdoutTruncated: true},
    new Error('Reader timed out'),
  ]) {
    response = failure;
    expect((await $.command.run({command: 'smart-router', args: 'logs'})).text).toContain('Retry the command');
  }
});

for (const mode of ['normal', 'server-review', 'gateway-alias', 'fallback-off', 'unavailable', 'denied', 'host-records-original', 'no-streamed-input', 'host-no-spawn']) {
  test(`native stream selection and permission preservation: ${mode}`, async ($, on) => {
    const host = $;
    const requests: any[] = [];
    const forwarded: any[] = [];
    const spawns: any[] = [];
    const traces: any[] = [];
    const selectedModel = (id: string) => (mode === 'gateway-alias' ? 'anthropic-aigw-77df06ea-' : '')
      + (id === 'one' ? 'system.ai.claude-haiku-5-5' : 'system.ai.claude-sonnet-5-5');
    on('env.get', ($, e) => ({value: (['server-review', 'gateway-alias'].includes(mode) && e.name === 'CLAUDE_CODE_AUTO_MODE_SERVER')
      || (mode === 'fallback-off' && e.name === 'DISABLE_TELEMETRY') ? '1' : undefined}));
    on('fs.read', () => ({value: '{"routeCommand":["/runtime/python","-m","ucode.cli","cowork-router-hook"]}'}));
    on('session.id', () => ({value: 'session-one'}));
    on('env.set', () => ({value: undefined}));
    // Only the external router process and native host are controlled; run the real module.
    on('process.run', ($, e) => {
      const payload = JSON.parse(e.init.stdin);
      if (payload.hook_event_name === 'NativeUsage') return {value: {exitCode: 0, stderr: '', stdout: payload.action === 'load' ? '{"snapshot":null}' : '{"ok":true}'}};
      if (payload.hook_event_name === 'NativeControl') return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
      if (payload.hook_event_name === 'NativeDisplay') {
        traces.push(payload); return {value: {exitCode: 0, stderr: '', stdout: '{}'}};
      }
      requests.push(payload);
      const model = selectedModel(payload.tool_use_id);
      // The router's reason may repeat the model; the truncated Desktop header drops that sentence.
      const repeat = mode === 'server-review' ? `Selected ${model.replace('system.ai.', '')}. ` : '';
      return {value: {exitCode: 0, stderr: '', stdout: mode === 'unavailable' ? '{}' : JSON.stringify({
        model,
        // The hook names the selection by its canonical id when the router returns one.
        ...(mode === 'gateway-alias' ? {display_model: `Team ${payload.tool_use_id}`}
          : mode === 'server-review' ? {display_model: model.replace('system.ai.', '')} : {}),
        rationale: `${repeat}Clear target for ${payload.tool_use_id}.`,
      })}};
    });
    on('tool.call', async (_context, e) => {
      forwarded.push(e);
      if (mode === 'denied') return {deny: 'User denied'};
      if (mode !== 'host-no-spawn') await host.agent.spawn(spawn(e.tool_use_id));
      return {result: 'Started'};
    });
    on('agent.spawn', ($, e) => {spawns.push(e); return {agentId: `child-${e.tool_use_id}`, model: e.model || e.parentModel};});
    on('turn.step', async function* ($, e) {
      yield {kind: 'text', index: 0, text: 'Delegating.'};
      for (const [index, id] of [[1, 'one'], [2, 'two']] as const) {
        if (['no-streamed-input', 'host-no-spawn'].includes(mode)) continue;
        yield {kind: 'tool', index, id, name: 'Agent'};
        yield {kind: 'input', index, json: JSON.stringify(input).slice(0, 20)};
        yield {kind: 'input', index, json: JSON.stringify(input).slice(20)};
      }
      yield {kind: 'stop', stopReason: 'tool_use', usage: null};
      return {turnId: e.turnId, index: e.index, answer: 'Delegating.', toolUses: [], stopReason: 'tool_use', usage: null};
    });
    const stream = $.turn.step({turnId: 'parent', index: 0, model: 'parent-model', messageCount: 1});
    const chunks: any[] = [];
    let item = await stream.next();
    while (!item.done) {chunks.push(item.value); item = await stream.next();}
    expect(item.value.answer).toBe('Delegating.');
    const early = !['fallback-off', 'no-streamed-input', 'host-no-spawn'].includes(mode);
    expect(requests.length).toBe(early ? 2 : 0);
    for (const [index, id] of [[1, 'one'], [2, 'two']] as const) {
      const rewritten = ['no-streamed-input', 'host-no-spawn'].includes(mode) ? input : JSON.parse(chunks.filter(c => c.kind === 'input' && c.index === index).map(c => c.json).join(''));
      if (mode === 'gateway-alias') {
        expect(rewritten).toEqual({...input, description: `Read invoice · Team ${id}`});
      } else if (mode === 'server-review') {
        // Only the description changes, so the server-reviewed call otherwise runs as streamed.
        expect(rewritten).toEqual({...input, description: `Read invoice · ${id === 'one' ? 'claude-haiku-5-5' : 'claude-sonnet-5-5'}`});
      } else if (early && mode !== 'unavailable') {
        expect(rewritten).toEqual({...input, description: `Smart Router · Selected: ${id === 'one' ? 'system.ai.claude-haiku-5-5' : 'system.ai.claude-sonnet-5-5'} · Task: Read invoice.txt · Reason: Clear target for ${id}.`});
      } else {expect(rewritten).toEqual(input);}
      const event = {tool: 'Agent' as const, tool_use_id: id, ...(mode === 'host-records-original' ? input : rewritten)};
      const result = await $.tool.call(event);
      expect(forwarded.at(-1)).toEqual(event);
      if (mode === 'denied') {expect(result.deny).toBe('User denied'); continue;}
      // A call that runs without its label gets the CLI's launch receipt so the parent can report the routing.
      const receipt = (result.context ?? []).filter((c: string) => c.startsWith('Smart Router launch: '));
      if (['fallback-off', 'host-records-original', 'no-streamed-input'].includes(mode)) {
        expect(receipt.length).toBe(1);
        expect(receipt[0]).toContain(`"agent_id":"child-${id}"`);
        expect(receipt[0]).toContain(`"router_reason":"Clear target for ${id}."`);
      } else {expect(receipt).toEqual([]);}
      if (mode !== 'host-no-spawn') expect(spawns.at(-1)).toEqual(mode === 'unavailable' ? spawn(id)
          : {...spawn(id), model: selectedModel(id)});
    }
    expect(requests.length).toBe(2);
    expect(requests.map(r => r.tool_input)).toEqual([input, input]);
    if (mode !== 'unavailable') {
      expect(traces.map(t => t.tool_use_id)).toEqual(['one', 'two']);
      expect(traces[0].display.native_call_has_label).toBe(!['fallback-off', 'host-records-original', 'no-streamed-input', 'host-no-spawn'].includes(mode));
      expect(traces[0].display.stream_label_produced).toBe(early);
      expect(traces[0].display.spawn_observed).toBe(!['denied', 'host-no-spawn'].includes(mode));
      expect(traces[0].display.tool_denied).toBe(mode === 'denied');
      expect(traces.every(t => t.tool_input === undefined)).toBe(true);
    }
    if (mode === 'denied') expect(spawns).toEqual([]);
  });
}

test('off discards a selection still returning from the router process', async ($, on) => {
  let started!: () => void;
  let release!: () => void;
  const waiting = new Promise<void>(resolve => { started = resolve; });
  const selected = new Promise<void>(resolve => { release = resolve; });
  const launched: any[] = [];
  on('session.id', () => ({value: 'session-one'}));
  on('fs.read', () => ({value: '{"routeCommand":["/runtime/python"]}'}));
  on('env.set', () => ({value: undefined}));
  on('process.run', async ($, e) => {
    const payload = JSON.parse(e.init.stdin);
    if (payload.hook_event_name === 'NativeRoute') {
      started();
      await selected;
      return {value: {exitCode: 0, stderr: '', stdout: '{"model":"system.ai.claude-haiku-5-5","rationale":"Simple task"}'}};
    }
    return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":false,"text":"Smart Router is off"}'}};
  });
  const host = $;
  on('tool.call', async ($, e) => {
    await host.agent.spawn(spawn(e.tool_use_id));
    return {result: 'Started'};
  });
  on('agent.spawn', ($, e) => {launched.push(e); return {agentId: 'child', model: e.model ?? e.parentModel};});
  const call = $.tool.call({tool: 'Agent', tool_use_id: 'one', ...input});
  await waiting;
  await $.command.run({command: 'smart-router', args: 'off'});
  release();
  await call;
  expect(launched).toEqual([spawn('one')]);
});

async function finishUsageStep(stream: AsyncGenerator<any, any, any>) {
  let item = await stream.next();
  while (!item.done) item = await stream.next();
  return item;
}

function usageHooks(on: On) {
  on('session.id', () => ({value: 'session-one'}));
  on('session.start', (_c, e) => ({cwd: e.cwd}));
  on('turn.complete', (_c, e) => ({text: e.answer}));
  on('command.register', () => ({value: undefined}));
  on('env.get', () => ({value: undefined}));
  on('env.set', () => ({value: undefined}));
  on('clock.now', () => ({value: 1700000000000}));
  on('fs.read', () => ({value: '{"routeCommand":["/runtime/python"]}'}));
}

test('usage loads and drains saves across restart without blocking steps', async ($, on) => {
  let loadStarted!: () => void, releaseLoad!: () => void, saveStarted!: () => void, releaseSave!: () => void, failedSave!: () => void;
  const loading = new Promise<void>(resolve => { loadStarted = resolve; });
  const loadGate = new Promise<void>(resolve => { releaseLoad = resolve; });
  const saving = new Promise<void>(resolve => { saveStarted = resolve; });
  const saveGate = new Promise<void>(resolve => { releaseSave = resolve; });
  const failed = new Promise<void>(resolve => { failedSave = resolve; });
  let firstLoad = true, firstSave = true, failNext = false;
  let persisted: any = {version: 2, session_id: 'session-one', entries: [
    {agent: 'main', baseline: 'main-model', served: 'main-model', usage: {input_tokens: 10}},
  ], pending_steps: 0};
  let report: any;
  usageHooks(on);
  on('process.run', async (_c, e) => {
    const payload = JSON.parse(e.init.stdin);
    if (payload.hook_event_name !== 'NativeUsage') return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
    if (payload.action === 'load') {
      if (firstLoad) { firstLoad = false; loadStarted(); await loadGate; }
      return {value: {exitCode: 0, stderr: '', stdout: JSON.stringify({snapshot: persisted})}};
    }
    if (payload.action === 'save') {
      if (firstSave) { firstSave = false; saveStarted(); await saveGate; }
      if (failNext) { failNext = false; failedSave(); return {value: {exitCode: 0, stderr: '', stdout: '{}'}}; }
      persisted = payload.snapshot;
      return {value: {exitCode: 0, stderr: '', stdout: '{"ok":true}'}};
    }
    report = payload.snapshot;
    persisted = report;
    return {value: {exitCode: 0, stderr: '', stdout: '{"text":"priced"}'}};
  });
  on('turn.step', async function* (_c, e) {
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 1}};
  });
  const first = finishUsageStep($.turn.step({turnId: 'first', index: 0, model: 'main-model', messageCount: 1} as any));
  await loading;
  expect((await first).done).toBe(true);
  releaseLoad();
  await $.turn.complete({answer: 'Done', isAborted: false});
  await saving;
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  expect((await finishUsageStep($.turn.step({turnId: 'second', index: 0, model: 'main-model', messageCount: 1} as any))).done).toBe(true);
  const pendingReport = $.command.run({command: 'smart-router', args: 'usage'});
  releaseSave();
  expect((await pendingReport).text).toBe('priced');
  expect(report.entries[0].usage.input_tokens).toBe(12);
  failNext = true;
  await $.turn.complete({answer: 'Done', isAborted: false});
  await failed;
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect(report.incomplete_usage).toBe(true);
});

test('usage retries a failed load and keeps completed steps', async ($, on) => {
  let failures = 2, report: any;
  let saved: any = {version: 2, session_id: 'session-one', entries: [
    {agent: 'main', baseline: 'main-model', served: 'main-model', usage: {input_tokens: 10}},
  ]};
  usageHooks(on);
  on('process.run', (_c, e) => {
    const payload = JSON.parse(e.init.stdin);
    if (payload.hook_event_name !== 'NativeUsage') return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
    if (payload.action === 'load') {
      if (failures-- > 0) return {value: {exitCode: 1, stderr: '', stdout: ''}};
      return {value: {exitCode: 0, stderr: '', stdout: JSON.stringify({snapshot: saved, incomplete: saved === null})}};
    }
    report = saved = payload.snapshot;
    return {value: {exitCode: 0, stderr: '', stdout: payload.action === 'save' ? '{"ok":true}' : '{"text":"priced"}'}};
  });
  on('turn.step', async function* (_c, e) {
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 1}};
  });
  expect((await $.command.run({command: 'smart-router', args: 'usage'})).text).toContain('Retry');
  await finishUsageStep($.turn.step({turnId: 'first', index: 0, model: 'main-model', messageCount: 1} as any));
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect((await $.command.run({command: 'smart-router', args: 'usage'})).text).toBe('priced');
  expect(report.entries[0].usage.input_tokens).toBe(11);
  saved = {version: 2, session_id: 'session-one', entries: [null]};
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  expect((await $.command.run({command: 'smart-router', args: 'usage'})).text).toBe('priced');
  expect(report.entries).toEqual([]);
  expect(report.incomplete_usage).toBe(true);
  saved = null;
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect(report.incomplete_usage).toBe(true);
});

test('a resumed routed child waits for a failed restore to recover', async ($, on) => {
  let releaseLoad!: () => void, loadStarted!: () => void, releaseChild!: () => void, childStarted!: () => void;
  const loadGate = new Promise<void>(resolve => { releaseLoad = resolve; });
  const loading = new Promise<void>(resolve => { loadStarted = resolve; });
  const childGate = new Promise<void>(resolve => { releaseChild = resolve; });
  const childRunning = new Promise<void>(resolve => { childStarted = resolve; });
  let firstLoad = true, report: any;
  let saved: any = {version: 2, session_id: 'session-one', entries: [],
    routed_agents: ['resumed-child'], routed_baselines: {'resumed-child': 'parent-model'}};
  usageHooks(on);
  on('process.run', async (_c, e) => {
    const payload = JSON.parse(e.init.stdin);
    if (payload.hook_event_name !== 'NativeUsage') return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
    if (payload.action === 'load') {
      if (firstLoad) { firstLoad = false; loadStarted(); await loadGate; return {value: {exitCode: 1, stderr: '', stdout: ''}}; }
      return {value: {exitCode: 0, stderr: '', stdout: JSON.stringify({snapshot: saved})}};
    }
    report = saved = payload.snapshot;
    return {value: {exitCode: 0, stderr: '', stdout: payload.action === 'save' ? '{"ok":true}' : '{"text":"priced"}'}};
  });
  on('turn.step', async function* (_c, e) {
    childStarted(); await childGate;
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 3}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await loading;
  const child = finishUsageStep($.turn.step({turnId: 'resumed', index: 0, agentId: 'resumed-child', model: 'child-model', messageCount: 1} as any));
  await childRunning;
  const failedReport = $.command.run({command: 'smart-router', args: 'usage'});
  releaseLoad();
  expect((await failedReport).text).toContain('Retry');
  releaseChild();
  await child;
  expect((await $.command.run({command: 'smart-router', args: 'usage'})).text).toBe('priced');
  expect(report.entries[0]).toMatchObject({agent: 'resumed-child', routed: true, baseline: 'parent-model', served: 'child-model', usage: {input_tokens: 3}});
  expect(report.requests[0].entry).toMatchObject({routed: true, baseline: 'parent-model'});
  expect(report.pending_steps).toBe(0);
  expect(report.incomplete_usage).toBe(false);
});

test('a displaced child cannot start a stale save', async ($, on) => {
  let releaseChild!: () => void, childStarted!: () => void;
  const childGate = new Promise<void>(resolve => { releaseChild = resolve; });
  const started = new Promise<void>(resolve => { childStarted = resolve; });
  let persisted: any, released = false, staleSaves = 0;
  usageHooks(on);
  on('process.run', (_c, e) => {
    const payload = JSON.parse(e.init.stdin);
    if (payload.hook_event_name !== 'NativeUsage') return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
    if (payload.action === 'load') return {value: {exitCode: 0, stderr: '', stdout: JSON.stringify({snapshot: persisted ?? null})}};
    if (payload.action === 'save' && released) staleSaves += 1;
    persisted = payload.snapshot;
    return {value: {exitCode: 0, stderr: '', stdout: payload.action === 'save' ? '{"ok":true}' : '{"text":"priced"}'}};
  });
  on('turn.step', async function* (_c, e) {
    if (e.agentId) { childStarted(); await childGate; }
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 1}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  const child = finishUsageStep($.turn.step({turnId: 'old', index: 0, agentId: 'child', model: 'child-model', messageCount: 1} as any));
  await started;
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await finishUsageStep($.turn.step({turnId: 'new', index: 0, model: 'main-model', messageCount: 1} as any));
  await $.command.run({command: 'smart-router', args: 'usage'});
  released = true;
  releaseChild();
  await child;
  await new Promise(resolve => setTimeout(resolve, 25));
  expect(staleSaves).toBe(0);
  expect(persisted.entries.map((entry: any) => entry.agent)).toEqual(['main']);
  expect(persisted.incomplete_usage).toBe(true);
});
