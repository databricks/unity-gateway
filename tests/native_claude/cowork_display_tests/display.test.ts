import type {On} from 'claude-code';
import {expect, test} from 'claude-code/testing';

async function finishStep(stream: AsyncGenerator<any, any, any>) {
  let item = await stream.next();
  while (!item.done) item = await stream.next();
  return item;
}

function usageHooks(on: On, fallbackOff = false) {
  on('session.id', () => ({value: 'session-one'}));
  on('session.start', (_c, e) => ({cwd: e.cwd}));
  on('turn.complete', (_c, e) => ({text: e.answer}));
  on('command.register', () => ({value: undefined}));
  on('env.get', (_c, e) => ({value: fallbackOff && e.name === 'DISABLE_TELEMETRY' ? '1' : undefined}));
  on('env.set', () => ({value: undefined}));
  on('clock.now', () => ({value: 1700000000000}));
  on('fs.read', () => ({value: '{"routeCommand":["/runtime/python","-m","ucode.cli","cowork-router-hook"],'
    + '"usageCommand":["/runtime/python","-m","ucode.cli","smart-router-usage"]}'}));
}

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

for (const fallbackOff of [false, true]) {
  test(`usage prices parent and routed child with fallback off: ${fallbackOff}`, async ($, on) => {
    const host = $;
    const runs: {argv: string[]; snapshot: any}[] = [];
    const alias = 'anthropic-aigw-' + ['system', 'ai', 'glm-5-3']
      .map(part => [...part].map(char => char.charCodeAt(0).toString().padStart(3, '0')).join('')).join('.');
    const usageMarkdown = 'Smart Routing usage\n\n| MODEL | COST |\n| --- | --- |\n| sample&#95;service | &#36;0.1233 |';
    let response: any = {exitCode: 0, stderr: '', stdout: usageMarkdown + '\n'};
    let bare = false;
    usageHooks(on, fallbackOff);
    on('process.run', (_c, e) => {
      if (e.argv.includes('smart-router-usage')) {
        if (e.argv.includes('--load') || e.argv.includes('--save')) return {value: {exitCode: 0, stderr: '', stdout: ''}};
        runs.push({argv: e.argv, snapshot: JSON.parse(e.init.stdin)});
        if (response instanceof Error) throw response;
        return {value: response};
      }
      const payload = JSON.parse(e.init.stdin);
      if (payload.hook_event_name === 'NativeControl') return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
      return {value: {exitCode: 0, stderr: '', stdout: '{"model":"system.ai.glm-5-3","rationale":"Simple task."}'}};
    });
    on('tool.call', async (_c, e) => ({result: 'Started'}));
    on('agent.spawn', (_c, e) => ({agentId: `child-${e.tool_use_id}`, model: e.model || e.parentModel}));
    const usageOf = (turn: any) => turn.agentId
      ? {input_tokens: 50, output_tokens: 5} : {input_tokens: 100, output_tokens: 10};
    on('turn.step', async function* (_c, e) {
      return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: bare ? null : usageOf(e)};
    });
    await finishStep(host.turn.step({turnId: 'parent', index: 0, model: 'system.ai.claude-sonnet-5-5', messageCount: 1} as any));
    await host.tool.call({tool: 'Agent', tool_use_id: 'one', ...input});
    await host.agent.spawn(spawn('one'));
    await finishStep(host.turn.step({turnId: 'switch', index: 0, model: 'system.ai.claude-opus-5-5', messageCount: 1} as any));
    await finishStep(host.turn.step({turnId: 'child', index: 0, agentId: 'child-one', model: alias, messageCount: 1} as any));
    await finishStep(host.turn.step({turnId: 'unrouted', index: 0, agentId: 'child-unrouted', model: 'system.ai.claude-haiku-5-5', messageCount: 1} as any));
    const report = await host.command.run({command: 'smart-router', args: 'usage'});
    expect(report.text).toBe(usageMarkdown);
    expect(runs.length).toBe(1);
    const argv = runs[0].argv;
    expect(argv[argv.indexOf('--session') + 1]).toBe('session-one');
    expect(argv[argv.indexOf('--config') + 1].endsWith('cowork-routing.json')).toBe(true);
    const snapshot = runs[0].snapshot;
    expect(snapshot.version).toBe(2);
    expect(snapshot.session_id).toBe('session-one');
    expect(snapshot.main_model).toBe('system.ai.claude-opus-5-5');
    expect(snapshot.routed_agents).toEqual(['child-one']);
    expect(snapshot.routed_baselines).toEqual({'child-one': 'system.ai.claude-sonnet-5-5'});
    expect(snapshot.pending_steps).toBe(0);
    expect(snapshot.incomplete_usage).toBe(false);
    expect(snapshot.entries).toEqual([
      {agent: 'main', baseline: 'system.ai.claude-sonnet-5-5', served: 'system.ai.claude-sonnet-5-5',
        usage: {input_tokens: 100, output_tokens: 10, cache_creation_input_tokens: 0, cache_read_input_tokens: 0}},
      {agent: 'main', baseline: 'system.ai.claude-opus-5-5', served: 'system.ai.claude-opus-5-5',
        usage: {input_tokens: 100, output_tokens: 10, cache_creation_input_tokens: 0, cache_read_input_tokens: 0}},
      {agent: 'child-one', baseline: 'system.ai.claude-sonnet-5-5', served: alias, routed: true,
        usage: {input_tokens: 50, output_tokens: 5, cache_creation_input_tokens: 0, cache_read_input_tokens: 0}},
      {agent: 'child-unrouted', baseline: 'system.ai.claude-haiku-5-5', served: 'system.ai.claude-haiku-5-5', routed: false,
        usage: {input_tokens: 50, output_tokens: 5, cache_creation_input_tokens: 0, cache_read_input_tokens: 0}},
    ]);
    expect(snapshot.requests.map((request: any) => request.at)).toEqual([1700000000, 1700000000, 1700000000, 1700000000]);
    response = new Error('Reader timed out');
    expect((await host.command.run({command: 'smart-router', args: 'usage'})).text).toContain('Retry the command');
    // A step whose response reached the provider without usable usage hides the estimate.
    runs.length = 0;
    bare = true;
    await finishStep(host.turn.step({turnId: 'parent', index: 1, model: 'system.ai.claude-sonnet-5-5', messageCount: 1} as any));
    response = {exitCode: 0, stderr: '', stdout: 'Smart Routing usage\n'};
    await host.command.run({command: 'smart-router', args: 'usage'});
    expect(runs[0].snapshot.incomplete_usage).toBe(true);
  });
}

test('restores partial usage and serializes saves before reporting', async ($, on) => {
  const writes: any[] = [];
  let releaseSave!: () => void;
  let signalSave!: () => void;
  const gate = new Promise<void>(resolve => { releaseSave = resolve; });
  const started = new Promise<void>(resolve => { signalSave = resolve; });
  usageHooks(on);
  on('process.run', async (_c, e) => {
    if (!e.argv.includes('smart-router-usage')) return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
    if (e.argv.includes('--load')) return {value: {exitCode: 0, stderr: '', stdout: JSON.stringify({
      version: 2, session_id: 'session-one', entries: [{agent: 'main', baseline: 'main-model', served: 'main-model', usage: {input_tokens: 100, cache_creation: {ephemeral_5m_input_tokens: 4}}}],
      requests: [{entry: {agent: 'main', baseline: 'main-model', served: 'main-model', usage: {input_tokens: 7}}, at: 1}],
      routed_agents: ['child-resumed'], routed_baselines: {'child-resumed': 'old-main'}, incomplete_usage: false, pending_steps: 0,
    })}};
    writes.push({save: e.argv.includes('--save'), snapshot: JSON.parse(e.init.stdin)});
    if (writes.length === 1) { signalSave(); await gate; }
    return {value: {exitCode: 0, stderr: '', stdout: e.argv.includes('--save') ? '' : 'Smart Routing usage'}};
  });
  on('turn.step', async function* (_c, e) {
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 10, output_tokens: 1}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  for (const turnId of ['first', 'second']) {
    await finishStep($.turn.step({turnId, index: 0, model: 'main-model', messageCount: 1} as any));
    await $.turn.complete({answer: 'Done', isAborted: false});
    if (turnId === 'first') await started;
  }
  await finishStep($.turn.step({turnId: 'child', index: 0, agentId: 'child-resumed', model: 'child-model', messageCount: 1} as any));
  const reporting = $.command.run({command: 'smart-router', args: 'usage'});
  releaseSave();
  expect((await reporting).text).toBe('Smart Routing usage');
  expect(writes.map(write => write.save)).toEqual([true, true, true, false]);
  expect(writes[0].snapshot.entries[0].usage.input_tokens).toBe(110);
  expect(writes.at(-1).snapshot.entries[0].usage).toEqual({input_tokens: 120, output_tokens: 2, cache_creation_input_tokens: 4, cache_read_input_tokens: 0, cache_creation: {ephemeral_5m_input_tokens: 4}});
  expect(writes.at(-1).snapshot.entries[1].baseline).toBe('old-main');
  expect(writes.at(-1).snapshot.entries[1].routed).toBe(true);
  expect(writes.at(-1).snapshot.requests[0].entry.usage).toEqual({input_tokens: 7, output_tokens: 0, cache_creation_input_tokens: 0, cache_read_input_tokens: 0});
});

for (const late of ['report', 'step']) {
  test(`late module load restores before ${late} can overwrite saved usage`, async ($, on) => {
    let persisted: any = {version: 2, session_id: 'session-one',
      entries: [{agent: 'main', baseline: 'main-model', served: 'main-model', usage: {input_tokens: 100}}],
      pending_steps: 0};
    let loads = 0;
    usageHooks(on);
    on('process.run', async (_c, e) => {
      if (e.argv.includes('--load')) {
        loads += 1;
        return {value: {exitCode: 0, stderr: '', stdout: JSON.stringify(persisted)}};
      }
      if (e.argv.includes('smart-router-usage')) {
        persisted = JSON.parse(e.init.stdin);
        return {value: {exitCode: 0, stderr: '', stdout: 'Smart Routing usage'}};
      }
      return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
    });
    on('turn.step', async function* (_c, e) {
      return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 10}};
    });
    // Cowork can load this module after session.start has already fired.
    if (late === 'step') await finishStep($.turn.step({turnId: 'late', index: 0, model: 'main-model', messageCount: 1} as any));
    await $.command.run({command: 'smart-router', args: 'usage'});
    expect(loads).toBe(1);
    expect(persisted.entries[0].usage.input_tokens).toBe(late === 'step' ? 110 : 100);
    expect(persisted.incomplete_usage).toBe(false);
  });
}

test('background child usage survives restart without another parent turn or report', async ($, on) => {
  let persisted: any;
  let savedChild!: () => void;
  const childDurable = new Promise<void>(resolve => { savedChild = resolve; });
  usageHooks(on);
  on('process.run', (_c, e) => {
    if (e.argv.includes('--load')) return {value: {exitCode: 0, stderr: '', stdout: persisted ? JSON.stringify(persisted) : ''}};
    if (e.argv.includes('smart-router-usage')) {
      persisted = JSON.parse(e.init.stdin);
      if (e.argv.includes('--save') && persisted.entries.some((entry: any) => entry.agent === 'background')) savedChild();
      return {value: {exitCode: 0, stderr: '', stdout: e.argv.includes('--save') ? '' : 'Smart Routing usage'}};
    }
    return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
  });
  on('turn.step', async function* (_c, e) {
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: e.agentId ? 7 : 10}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await finishStep($.turn.step({turnId: 'parent', index: 0, model: 'main-model', messageCount: 1} as any));
  await $.turn.complete({answer: 'Done', isAborted: false});
  await finishStep($.turn.step({turnId: 'child', index: 0, agentId: 'background', model: 'child-model', messageCount: 1} as any));
  await childDurable;
  const before = JSON.stringify(persisted.entries);
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect(JSON.stringify(persisted.entries)).toBe(before);
  expect(persisted.entries.map((entry: any) => entry.usage.input_tokens)).toEqual([10, 7]);
  expect(persisted.pending_steps).toBe(0);
  expect(persisted.incomplete_usage).toBe(false);
});

test('slow usage restore does not delay session start or inference', async ($, on) => {
  let releaseLoad!: () => void;
  const gate = new Promise<void>(resolve => { releaseLoad = resolve; });
  let snapshot: any;
  usageHooks(on);
  on('process.run', async (_c, e) => {
    if (e.argv.includes('--load')) { await gate; return {value: {exitCode: 0, stderr: '', stdout: ''}}; }
    if (e.argv.includes('smart-router-usage')) {
      snapshot = JSON.parse(e.init.stdin);
      return {value: {exitCode: 0, stderr: '', stdout: 'Smart Routing usage'}};
    }
    return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
  });
  on('turn.step', async function* (_c, e) {
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 1}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  // The step result arrives while the restore is still pending.
  expect((await finishStep($.turn.step({turnId: 'turn', index: 0, model: 'main-model', messageCount: 1} as any))).done).toBe(true);
  releaseLoad();
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect(snapshot.entries.map((entry: any) => entry.usage.input_tokens)).toEqual([1]);
  expect(snapshot.pending_steps).toBe(0);
  expect(snapshot.incomplete_usage).toBe(false);
});

test('a failed usage save marks the estimate incomplete', async ($, on) => {
  let snapshot: any;
  usageHooks(on);
  on('process.run', (_c, e) => {
    if (e.argv.includes('--load')) return {value: {exitCode: 0, stderr: '', stdout: ''}};
    if (e.argv.includes('--save')) return {value: {exitCode: 1, stderr: 'disk full', stdout: ''}};
    if (e.argv.includes('smart-router-usage')) {
      snapshot = JSON.parse(e.init.stdin);
      return {value: {exitCode: 0, stderr: '', stdout: 'Smart Routing usage'}};
    }
    return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
  });
  on('turn.step', async function* (_c, e) {
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 1}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await finishStep($.turn.step({turnId: 'turn', index: 0, model: 'main-model', messageCount: 1} as any));
  await $.turn.complete({answer: 'Done', isAborted: false});
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect(snapshot.incomplete_usage).toBe(true);
});

test('a session restart during a step leaves the new accounting valid', async ($, on) => {
  let releaseStep!: () => void;
  let signalStep!: () => void;
  const gate = new Promise<void>(resolve => { releaseStep = resolve; });
  const stepped = new Promise<void>(resolve => { signalStep = resolve; });
  let snapshot: any;
  usageHooks(on);
  on('process.run', (_c, e) => {
    if (e.argv.includes('--load')) return {value: {exitCode: 0, stderr: '', stdout: ''}};
    if (e.argv.includes('smart-router-usage')) {
      snapshot = JSON.parse(e.init.stdin);
      return {value: {exitCode: 0, stderr: '', stdout: 'Smart Routing usage'}};
    }
    return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
  });
  on('turn.step', async function* (_c, e) {
    signalStep();
    await gate;
    return {turnId: e.turnId, index: e.index, answer: 'Done', toolUses: [], usage: {input_tokens: 1}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  const result = finishStep($.turn.step({turnId: 'turn', index: 0, model: 'main-model', messageCount: 1} as any));
  await stepped;
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  releaseStep();
  await result;
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect(snapshot.pending_steps).toBe(0);
  expect(snapshot.entries).toEqual([]);
});

test('aborted forwarded usage remains incomplete', async ($, on) => {
  let snapshot: any;
  usageHooks(on);
  on('process.run', (_c, e) => {
    if (e.argv.includes('--load')) return {value: {exitCode: 0, stderr: '', stdout: ''}};
    if (e.argv.includes('smart-router-usage')) {
      snapshot = JSON.parse(e.init.stdin);
      return {value: {exitCode: 0, stderr: '', stdout: e.argv.includes('--save') ? '' : 'Smart Routing usage'}};
    }
    return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
  });
  on('turn.step', async function* () { throw new Error('interrupted'); });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  let failed = false;
  try { await finishStep($.turn.step({turnId: 'turn', index: 0, model: 'main-model', messageCount: 1} as any)); }
  catch { failed = true; }
  expect(failed).toBe(true);
  await $.turn.complete({answer: '', isAborted: true});
  await $.command.run({command: 'smart-router', args: 'usage'});
  expect(snapshot.incomplete_usage).toBe(true);
});

test('failed usage restore never overwrites saved accounting', async ($, on) => {
  const calls: string[][] = [];
  usageHooks(on);
  on('process.run', (_c, e) => {
    if (e.argv.includes('smart-router-usage')) { calls.push(e.argv); return {value: {exitCode: 1, stderr: 'failed', stdout: ''}}; }
    return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
  });
  await $.session.start({surface: 'terminal', isInteractive: true, cwd: '/work'});
  await $.turn.complete({answer: 'Done', isAborted: false});
  for (let attempt = 0; attempt < 2; attempt++) {
    expect((await $.command.run({command: 'smart-router', args: 'usage'})).text).toContain('Start a new task');
  }
  expect(calls.length).toBe(1);
  expect(calls[0]).toContain('--load');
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
      if (payload.hook_event_name === 'NativeControl') return {value: {exitCode: 0, stderr: '', stdout: '{"enabled":true}'}};
      if (payload.hook_event_name === 'NativeDisplay') {
        traces.push(payload); return {value: {exitCode: 0, stderr: '', stdout: '{}'}};
      }
      requests.push(payload);
      const model = selectedModel(payload.tool_use_id);
      // The router's reason may repeat the model; the truncated Desktop header drops that sentence.
      const repeat = mode === 'server-review' ? `Selected ${model.replace('system.ai.', '')}. ` : '';
      return {value: {exitCode: 0, stderr: '', stdout: mode === 'unavailable' ? '{}' : JSON.stringify({
        model, ...(mode === 'gateway-alias' ? {display_model: `Team ${payload.tool_use_id}`} : {}),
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
