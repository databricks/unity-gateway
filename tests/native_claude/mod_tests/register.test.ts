import type { AgentInfo, On } from 'claude-code';
import { expect, mock, test } from 'claude-code/testing';
import { mergeExtraBody } from '../hooks/extra-body.ts';
import { parseSmartRouterCommand } from '../hooks/isaac-feedback.ts';
import { resolveAutoModel, sameAutoTarget } from '../hooks/auto-model.ts';
import { formatElapsed, helperSummary } from '../hooks/smart-routing-status.ts';

const CALLER_BODY = '{"caller_field":"keep"}';
const ROUTED = {
  ENABLE_SMART_ROUTING_V2: '0',
  ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '1',
  ENABLE_SMART_ROUTER_ORCHESTRATOR: '1',
  unset: [],
};
const start = { surface: 'terminal', isInteractive: true, cwd: '/work' } as const;

function setup(on: On, { launched = true, sessionId = async () => ({ value: 'session-1' }) } = {}) {
  on('session.id', sessionId);
  on('fs.exists', () => ({ value: false }));

  // A routed launch puts its flags in the environment; session.start reads them back
  // so a reload keeps the toggle the session last applied.
  const env: Record<string, string | undefined> = {
    UCODE_AGENT_LABELS_DIR: '/plugin-data',
    CLAUDE_CODE_EXTRA_BODY: CALLER_BODY,
    ENABLE_SMART_ROUTING_V2: launched ? ROUTED.ENABLE_SMART_ROUTING_V2 : '0',
    ENABLE_SMART_ROUTING_SUBAGENT_ONLY: launched ? ROUTED.ENABLE_SMART_ROUTING_SUBAGENT_ONLY : '0',
    ENABLE_SMART_ROUTER_ORCHESTRATOR: launched ? ROUTED.ENABLE_SMART_ROUTER_ORCHESTRATOR : '0',
  };
  const writes: string[] = [];
  on('env.get', ($, e) => ({ value: env[e.name] }));
  on('env.set', ($, e) => {
    writes.push(e.name);
    env[e.name] = e.value;
    return { value: undefined };
  });
  return { env, writes };
}

test('session start moves only the routing flags and forwards the event and result', { options: ROUTED }, async ($, on) => {
  const { env, writes } = setup(on);
  let calls = 0;
  on('session.start', ($, e) => {
    calls += 1;
    expect(e).toMatchObject(start);
    return { cwd: '/resolved-work' };
  });

  const result = await $.session.start(start);
  expect(calls).toBe(1);
  expect(result).toEqual({ cwd: '/resolved-work' });
  // The recipe never comes from here: ug's managed policy-tier mod alone writes the body.
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(CALLER_BODY);
  expect(writes).not.toContain('CLAUDE_CODE_EXTRA_BODY');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
});

test('an Auto flag without a launch picker leaves model and effort commands native', {
  options: { ...ROUTED, ENABLE_SMART_ROUTER_AUTO_MODE: '1' },
}, async ($, on) => {
  const { env } = setup(on);
  env.ENABLE_SMART_ROUTER_AUTO_MODE = '1';
  const registered: string[] = [];
  const commands: { command: string; args: string }[] = [];
  on('session.start', () => ({ cwd: '/work' }));
  on('command.register', ($, e) => {
    registered.push(e.name);
    return { value: undefined };
  });
  on('command.run', ($, e) => {
    commands.push({ command: e.command, args: e.args });
    return { ref: 1, text: `native ${e.command} ${e.args}` };
  });
  on('ui.invalidate', () => ({ value: undefined }));
  await $.session.start(start);

  expect((await $.command.run({ command: 'model', args: 'sonnet' })).text).toBe('native model sonnet');
  expect((await $.command.run({ command: 'effort', args: 'high' })).text).toBe('native effort high');
  expect(commands).toEqual([{ command: 'model', args: 'sonnet' }, { command: 'effort', args: 'high' }]);
  expect(registered).not.toContain('auto');
});

test('a toggle moves the flags and never the protected body', { options: { ...ROUTED, ENABLE_SMART_ROUTING_EFFORT: '1' } }, async ($, on) => {
  const { env, writes } = setup(on);
  // A routed launch supplies the session controls the toggle must also reach.
  env.ENABLE_SMART_ROUTING_EFFORT = '1';
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  on('process.run', () => ({ value: { exitCode: 0, stdout: '', stderr: '' } }));
  on('session.start', ($, e) => ({ cwd: e.cwd }));
  await $.session.start(start);

  const reply = await $.command.run({ command: 'smart-router', args: 'off' });

  expect(reply.text).toBe('Smart Router is off');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  expect(env.ENABLE_SMART_ROUTING_EFFORT).toBe('0');
  await $.command.run({ command: 'smart-router', args: 'on' });
  expect(env.ENABLE_SMART_ROUTING_EFFORT).toBe('1');
  expect(writes).not.toContain('CLAUDE_CODE_EXTRA_BODY');
  // A body that is not even a JSON object is no concern of the session mod's.
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(CALLER_BODY);
});

test('a launch without routing keeps the command inert', { options: { ...ROUTED, ENABLE_SMART_ROUTING_SUBAGENT_ONLY: '0' } }, async ($, on) => {
  const { env } = setup(on, { launched: false });
  on('session.start', () => ({ cwd: '/work' }));
  await $.session.start(start);

  const reply = await $.command.run({ command: 'smart-router', args: 'off' });

  expect(reply.text).toContain('was not enabled');
  const explain = await $.command.run({ command: 'smart-router', args: 'explain on' });
  expect(explain.text).toBe('Usage: /smart-router on|off|logs|usage');
  const invalidExplain = await $.command.run({ command: 'smart-router', args: 'explain invalid' });
  expect(invalidExplain.text).toBe('Usage: /smart-router on|off|logs|usage');
  expect(env.CLAUDE_CODE_EXTRA_BODY).toBe(CALLER_BODY);
});

test('merging keeps other request metadata and rejects a non-object body', async () => {
  expect(JSON.parse(mergeExtraBody('{"caller":1,"label":"old"}', { label: 'new', nested: { enabled: true } })))
    .toEqual({ caller: 1, label: 'new', nested: { enabled: true } });
  expect(JSON.parse(mergeExtraBody(undefined, { value: 42 }))).toEqual({ value: 42 });
  for (const raw of ['null', '[]', 'true', '1', '"text"', 'broken']) {
    expect(() => mergeExtraBody(raw, {})).toThrow();
  }
});

const ABOVE_PROMPT = { plugin: 'ug-smart-router', surface: 'terminal', component: 'AbovePrompt', props: {} } as const;

const hasBand = (tree: unknown): boolean => JSON.stringify(tree).includes('unity gateway smart router');

// The engine's own process, drawing, prompt, and turn answers sit beneath the mod, and
// session controls are available so toggles succeed.
function engine(on: On, env: Record<string, string | undefined>, agents: AgentInfo[] = []) {
  const clock = mock.clock(on);
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.UCODE_SESSION_ENV_FILE = '/session/env.json';
  on('process.run', () => ({ value: { exitCode: 0, stdout: '', stderr: '' } }));
  on('ui.render', { component: 'AbovePrompt' }, ($, e) => $.ui.resolve(e).Text({ children: ['theirs'] }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('turn.complete', () => ({ text: '' }));
  on('agent.list', () => ({ value: agents }));
  // The engine draws the prompt hint row from the tail the mod passes down.
  const tails: unknown[] = [];
  on('ui.render', { component: 'PromptHint' }, ($, e) => {
    tails.push(e.props.tail);
    return $.ui.resolve(e).Text({ children: ['hint'] });
  });
  return { tails, clock };
}

// The tail the mod hands the engine for the prompt hint row under the input.
async function hintTail($: any, tails: unknown[]): Promise<unknown> {
  tails.length = 0;
  await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
  return tails.at(-1);
}

test('native Auto aliases preserve the configured digest, mapping and context', () => {
  const model = 'system.ai.claude-opus-4-6[1m]';
  const alias = 'ug-auto-111111111111-claude-opus-4-6[1m]';
  const bare = 'ug-auto-222222222222-claude-opus-4-6';
  const auto = {model: alias, mainModel: model, storeKey: 'main', description: 'Auto', models: [
    {model, label: '1M', autoModel: alias}, {model: model.slice(0, -4), label: 'bare', autoModel: bare},
  ]};
  const overrides = {[alias]: model, [bare]: model.slice(0, -4)};
  for (const selected of [alias, alias.slice(0, -4)]) {
    expect(resolveAutoModel(auto, selected)).toBe(alias);
    expect(sameAutoTarget(auto, model, selected, overrides)).toBe(true);
    expect(sameAutoTarget(auto, selected, alias, overrides)).toBe(true);
    expect(sameAutoTarget(auto, bare, selected, overrides)).toBe(false);
    expect(sameAutoTarget(auto, model.slice(0, -4), selected, overrides)).toBe(false);
    expect(sameAutoTarget(auto, model, selected, {[alias]: model.slice(0, -4)})).toBe(false);
  }
  for (const manual of [model, model.slice(0, -4), bare + '[1m]', alias.replace('111111111111', '333333333333').slice(0, -4)]) {
    expect(resolveAutoModel(auto, manual)).toBe(manual);
    expect(sameAutoTarget(auto, model, manual, overrides)).toBe(false);
  }
});

test('the band hides after a turn and returns after a toggle while the hint row tracks the state', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  const hint = () => hintTail($, tails);
  const band = await $.ui.mount(ABOVE_PROMPT);
  expect(hasBand(await band.drawn())).toBe(true);
  expect(await hint()).toBe('smart router ON');

  // The band stays through the prompt it first appears with.
  await $.prompt.submit({ text: 'first' });
  expect(hasBand(await band.drawn())).toBe(true);
  await $.turn.complete({ answer: 'done' });
  const hidden = await band.drawn();
  expect(hasBand(hidden)).toBe(false);
  expect(JSON.stringify(hidden)).toContain('theirs');
  // The hint row keeps the state once the band hides.
  expect(await hint()).toBe('smart router ON');

  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBe('Smart Router is off');
  expect(hasBand(await band.drawn())).toBe(true);
  // The hint row flips with the toggle, not after the next turn.
  expect(await hint()).toBe('smart router OFF');
  await $.prompt.submit({ text: 'second' });
  await $.turn.complete({ answer: 'done' });
  expect(hasBand(await band.drawn())).toBe(false);
  expect(await hint()).toBe('smart router OFF');
});

test('the hint row reads ON or OFF from each toggle through the second turn', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  const hint = () => hintTail($, tails);
  expect(await hint()).toBe('smart router ON');

  for (const [action, state] of [['off', 'OFF'], ['on', 'ON'], ['off', 'OFF'], ['on', 'ON']] as const) {
    await $.command.run({ command: 'smart-router', args: action });
    const expected = `smart router ${state}`;
    expect(await hint()).toBe(expected);
    for (const text of ['first', 'second']) {
      await $.prompt.submit({ text: `${text} after ${action}` });
      expect(await hint()).toBe(expected);
      await $.turn.complete({ answer: 'done' });
      expect(await hint()).toBe(expected);
    }
  }
});

test('the hint row keeps a tail another hook already set', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: 'theirs' } });
  expect(tails.at(-1)).toBe('theirs · smart router ON');
});

test('the hint row counts running subagents across parent turns and routing toggles', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const agents: AgentInfo[] = ['pending', 'waiting', 'idle', 'completed', 'failed', 'killed'].map((status) => ({
    id: status, description: status, type: 'general-purpose', status,
  }));
  const { tails, clock } = engine(on, env, agents);
  const row = await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: 'theirs' } });
  const hint = async () => {
    await clock.advance(1000);
    await row.drawn();
    return tails.at(-1);
  };
  expect(await hint()).toBe('theirs · smart router ON');
  const renders = tails.length;
  await hint();
  expect(tails.length).toBe(renders);

  agents.push({ id: 'a', description: 'First', type: 'Explore', status: 'running' });
  expect(await hint()).toMatch(/^theirs · smart router ON · 1 subagent running: First \d+s$/);
  agents.push({ id: 'b', description: 'Second', type: 'general-purpose', status: 'running' });
  expect(await hint()).toMatch(/^theirs · smart router ON · 2 subagents running: First \d+s, Second \d+s$/);

  await $.prompt.submit({ text: 'Wait for the background agents.' });
  await $.turn.complete({ answer: 'Waiting.' });
  expect(await hint()).toMatch(/^theirs · smart router ON · 2 subagents running: First \d+s, Second \d+s$/);
  await $.command.run({ command: 'smart-router', args: 'off' });
  expect(await hint()).toMatch(/^theirs · smart router OFF · 2 subagents running: First \d+s, Second \d+s$/);

  agents[agents.length - 1].status = 'completed';
  expect(await hint()).toMatch(/^theirs · smart router OFF · 1 subagent running: First \d+s$/);
  agents[agents.length - 2].status = 'killed';
  expect(await hint()).toBe('theirs · smart router OFF');
  await row.unmount();
});

test('the hint row lists each running helper with its elapsed time', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const agents: AgentInfo[] = [
    { id: 'a', description: 'Alpha', type: 'Explore', status: 'running' },
    { id: 'b', description: 'Beta', type: 'Explore', status: 'running' },
    { id: 'c', description: 'Gamma', type: 'Explore', status: 'running' },
  ];
  const { tails, clock } = engine(on, env, agents);
  const row = await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
  const hint = async () => {
    await clock.advance(1000);
    await row.drawn();
    return String(tails.at(-1));
  };
  expect(await hint()).toMatch(/3 subagents running: Alpha 0s, Beta 0s, Gamma 0s$/);
  await clock.advance(64_000);
  expect(await hint()).toMatch(/3 subagents running: Alpha 1m, Beta 1m, Gamma 1m$/);
  agents[0].status = 'completed';
  expect(await hint()).toMatch(/2 subagents running: Beta 1m, Gamma 1m$/);
  // A finished parent turn must not restart the helpers' timers.
  await $.prompt.submit({ text: 'Still waiting on the helpers.' });
  await $.turn.complete({ answer: 'Waiting.' });
  expect(await hint()).toMatch(/2 subagents running: Beta 1m, Gamma 1m$/);
  agents[1].status = 'completed';
  agents[2].status = 'completed';
  expect(await hint()).toBe('smart router ON');
  await row.unmount();
});

test('the hint row folds helpers past the width budget into +N more', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const long = 'N'.repeat(20);
  const agents: AgentInfo[] = Array.from({ length: 8 }, (_, index): AgentInfo => ({
    id: `wide-${index}`, description: `${long}${index}`, type: 'Explore', status: 'running',
  }));
  const { tails, clock } = engine(on, env, agents);
  const row = await $.ui.mount({ ...ABOVE_PROMPT, component: 'PromptHint', props: { tail: '' } });
  await clock.advance(1000);
  await row.drawn();
  const tail = String(tails.at(-1));
  expect(tail).toContain('8 subagents running');
  expect(tail).toContain(`${long}0`);
  const listed = tail.slice(tail.indexOf('running: ') + 'running: '.length);
  const folded = listed.match(/, \+(\d+) more$/);
  expect(folded).not.toBeNull();
  const shownNames = listed.slice(0, listed.length - folded![0].length).split(', ');
  expect(shownNames.length + Number(folded![1])).toBe(8);
  await row.unmount();
});

test('formatElapsed rounds down so the row stays still', () => {
  expect(formatElapsed(0)).toBe('0s');
  expect(formatElapsed(7)).toBe('5s');
  expect(formatElapsed(59)).toBe('55s');
  expect(formatElapsed(60)).toBe('1m');
  expect(formatElapsed(3599)).toBe('59m');
  expect(formatElapsed(3600)).toBe('1h00m');
  expect(formatElapsed(-3)).toBe('0s');
});

test('helperSummary truncates names and folds entries past the budget', () => {
  expect(helperSummary([{ name: 'N'.repeat(30) }])).toBe('N'.repeat(24));
  expect(helperSummary([{ name: 'Otter', model: 'glm-5', seconds: 12 }])).toBe('Otter glm-5 10s');
  expect(helperSummary([{ name: 'Alone' }])).toBe('Alone');
  const entry = { name: 'N'.repeat(24), seconds: 0 };
  expect(helperSummary([entry, entry, entry, entry]))
    .toBe([`${entry.name} 0s`, `${entry.name} 0s`, `${entry.name} 0s`].join(', ') + ', +1 more');
  // A first entry that alone passes the budget still shows rather than folding everything.
  const huge = { name: 'N'.repeat(24), model: 'M'.repeat(80), seconds: 0 };
  expect(helperSummary([huge, entry])).toBe(`${huge.name} ${huge.model} 0s, +1 more`);
});

test('the band is gone by the second turn after either toggle', { options: ROUTED }, async ($, on) => {
  const { env } = setup(on);
  const { tails } = engine(on, env);
  const band = await $.ui.mount(ABOVE_PROMPT);
  const turn = async (text: string) => {
    await $.prompt.submit({ text });
    await $.turn.complete({ answer: 'done' });
  };
  await turn('launch turn');
  expect(hasBand(await band.drawn())).toBe(false);

  for (const [action, pill] of [['off', ' OFF '], ['on', ' ON ']] as const) {
    expect((await $.command.run({ command: 'smart-router', args: action })).text).toBe(`Smart Router is ${action}`);
    const shown = await band.drawn();
    expect(hasBand(shown)).toBe(true);
    expect(JSON.stringify(shown)).toContain(pill);

    // First turn after the toggle: the band shows while it runs, then hides.
    await $.prompt.submit({ text: `first after ${action}` });
    expect(hasBand(await band.drawn())).toBe(true);
    await $.turn.complete({ answer: 'done' });
    expect(hasBand(await band.drawn())).toBe(false);

    // Second turn: the band stays gone throughout.
    await $.prompt.submit({ text: `second after ${action}` });
    expect(hasBand(await band.drawn())).toBe(false);
    await $.turn.complete({ answer: 'done' });
    expect(hasBand(await band.drawn())).toBe(false);
  }
});

const ORCHESTRATED = { ...ROUTED, orchestratorInstructions: 'Delegate under the orchestrator.', orchestratorTurnMarker: 'orchestrator-turn-native' };
const RECORDED = { ...ORCHESTRATED, installedSkillRecord: '/session/env.installed-skills.json' };
const CONTINUE = 'To continue a previously spawned agent, use SendMessage';
const ROUTING_GUIDANCE = "Smart Router selects the execution model for each task-role subagent. This tool's built-in model choices are not Smart Router's model catalog. Do not infer that a requested model is unavailable because it is absent from this tool's choices. For a requested name outside those choices, launch a general-purpose subagent without the model argument. Do not refuse a requested spawn on that basis. After launch, use the launch receipt to identify the model actually used. In ordinary progress updates and answers, identify only the model actually launched. Do not repeat or contrast the requested model, or discuss model availability or tool limitations, unless the user explicitly asks about that difference.";

// The orchestrator replaces the host's Agent advice but keeps its Usage notes section.
function agentDescriber($: any, on: On) {
  setup(on);
  on('tool.describe', ($, e) => ({ description: e.description }));
  return async (host: string): Promise<string> =>
    (await $.tool.describe({ tool: 'Agent', description: host })).description;
}

test('the host Usage notes survive the orchestrator description', { options: ORCHESTRATED }, async ($, on) => {
  const describe = agentDescriber($, on);
  const host = 'When in doubt, don\'t spawn.\n## Usage notes\n- Runs in the background.\n- Resume with SendMessage.\n## When to fork\nPolicy.';
  expect(await describe(host))
    .toBe(`Delegate under the orchestrator.\n\n## Usage notes\n\n- Runs in the background.\n- Resume with SendMessage.\n\n${ROUTING_GUIDANCE}`);
});

test('a host description without Usage notes keeps the continuation note', { options: ORCHESTRATED }, async ($, on) => {
  const describe = agentDescriber($, on);
  // Neither a missing section nor an empty one may drop the continuation mechanics.
  for (const host of ['Policy only.', 'Policy.\n## Usage notes\n\n## When to fork\nPolicy.']) {
    const description = await describe(host);
    expect(description.startsWith('Delegate under the orchestrator.\n\n## Usage notes\n\n- ')).toBe(true);
    expect(description).toContain(CONTINUE);
    expect(description).toContain('starts a fresh agent with no memory of prior runs');
    expect(description).not.toContain('Policy');
    expect(description).not.toContain('fork');
  }
});

test('the continuation note keeps the fork exception when the host offers forks', { options: ORCHESTRATED }, async ($, on) => {
  const describe = agentDescriber($, on);
  const host = 'Policy.\n- Use SendMessage; a new call starts fresh (except subagent_type: "fork", which inherits your context).';
  const description = await describe(host);
  expect(description).toContain('starts a fresh agent with no memory of prior runs (except subagent_type: "fork"), so the prompt');
  expect(description).not.toContain('Policy');
});


test('subagent routing guidance preserves the host description and is absent when routing is off', {options: ROUTED}, async ($, on) => {
  const {env} = setup(on);
  on('tool.describe', ($, e) => ({description: e.description}));
  const host = 'Native tool instructions and permissions.';
  const describe = () => $.tool.describe({tool: 'Agent', description: host});
  const routed = (await describe()).description;
  expect(routed).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY = '0';
  expect((await describe()).description).toBe(host);
});

const CLI_OFF = ['/ug/python', '-m', 'ucode.cli', 'claude', '--disable-smart-routing'];
const REASON = 'The routed model was too slow';
const WITH_ISAAC = { ...ROUTED, isaacExecutable: '/isaac/bin/isaac', isaacFeedbackDirectory: '/isaac/feedback' };
const FEEDBACK_PANE = {
  plugin: 'ug-smart-router', surface: 'terminal', component: 'Pane', requestId: 'smart-router-feedback',
  props: { title: 'Turn Smart Router off', isFocused: true, bodyColumns: 56, placement: 'dock', scroll: { offset: 0, bodyRows: 6 }, view: {} },
} as const;

// Isaac's feedback rule is on and the engine answers the form's panes, logs, and processes.
function feedbackSession(on: On, extra: Record<string, string> = {}, offExitCode = 0) {
  const { env, writes } = setup(on);
  Object.assign(env, {
    ISAAC_SMART_ROUTER_FEEDBACK: '1',
    UCODE_SMART_ROUTER_PYTHON: '/ug/python',
    UCODE_SESSION_ENV_FILE: '/session/env.json',
    ...extra,
  });
  const runs: (readonly string[])[] = [];
  const logs: string[] = [];
  const panes: string[] = [];
  on('process.run', ($, e) => {
    runs.push(e.argv);
    const exitCode = e.argv.includes('--disable-smart-routing') ? offExitCode : 0;
    return { value: { exitCode, stdout: e.argv.includes('--inspect-target') ? '{"message_id":"m1"}' : '', stderr: '' } };
  });
  on('ui.log', ($, e) => {
    logs.push(e.text);
    return { value: undefined };
  });
  on('ui.toast', () => ({ value: undefined }));
  on('ui.open', ($, e) => {
    panes.push(e.id);
    return { value: { isPlaced: true } };
  });
  on('ui.close', () => ({ value: undefined }));
  return { env, writes, runs, logs, panes };
}

test('an omni launch skips the form only for an off marked --feedback-collected', { options: ROUTED }, async ($, on) => {
  const { env, runs } = feedbackSession(on);
  const off = async (args: string) => (await $.command.run({ command: 'smart-router', args })).text;

  // Without Isaac's executable the form cannot open, so a form off keeps routing on.
  expect(await off('off --feedback-collected')).toContain('Smart Router is still on');
  env.ISAAC_LAUNCH_MODE = 'omni';
  expect(await off('off')).toContain('Smart Router is still on');
  expect(runs).toEqual([]);

  expect(await off('off --feedback-collected')).toBe('Smart Router is off');
  expect(runs).toEqual([CLI_OFF]);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
});

test('--feedback-collected is accepted only after off', { options: ROUTED }, async ($, on) => {
  const { env, writes, runs } = feedbackSession(on, { ISAAC_LAUNCH_MODE: 'omni' });
  const initial = { ...env };
  for (const args of [
    'explain on', 'explain off', 'explain latest',
    ' explain\t on ', ' explain\t latest ', ' explain\t off ',
    'on --feedback-collected', 'off --feedback-collected now', 'off --feedback', '--feedback-collected',
  ]) {
    expect(parseSmartRouterCommand(args)).toBeUndefined();
    expect((await $.command.run({ command: 'smart-router', args })).text).toBe('Usage: /smart-router on|off|logs|usage');
  }
  expect(env).toEqual(initial);
  expect(writes).toEqual([]);
  expect(runs).toEqual([]);
  env.ISAAC_LAUNCH_MODE = undefined;
  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text)
    .toContain('Smart Router is still on');

  // Without Isaac's feedback rule the flag changes nothing.
  env.ISAAC_SMART_ROUTER_FEEDBACK = '0';
  env.ISAAC_LAUNCH_MODE = undefined;
  expect((await $.command.run({ command: 'smart-router', args: ' off  --feedback-collected ' })).text).toBe('Smart Router is off');
  expect(runs).toEqual([CLI_OFF]);
});

test('an omni off without the flag asks for the reason and logs the off', { options: WITH_ISAAC }, async ($, on) => {
  const { env, runs, logs, panes } = feedbackSession(on, { ISAAC_LAUNCH_MODE: 'omni' });

  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBeUndefined();
  expect(panes).toEqual(['smart-router-feedback']);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');

  const form = await $.ui.mount(FEEDBACK_PANE);
  await form.input({ key: 'reason', text: REASON });
  expect(runs).toContainEqual([...CLI_OFF, '--smart-router-feedback', REASON]);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
  // The form's off has no command reply, so the log line is its record.
  expect(logs.at(-1)).toBe('Smart Router is off');
  await form.unmount();
});

test('cancelling an omni off form keeps routing on without a reply', { options: WITH_ISAAC }, async ($, on) => {
  const { env, runs, logs } = feedbackSession(on, { ISAAC_LAUNCH_MODE: 'omni' });

  expect((await $.command.run({ command: 'smart-router', args: 'off' })).text).toBeUndefined();
  const form = await $.ui.mount(FEEDBACK_PANE);
  await form.press({ key: 'cancel' });
  expect(runs.some((argv) => argv.includes('--disable-smart-routing'))).toBe(false);
  expect(logs).toEqual([]);
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  await form.unmount();
});

test('a failed off from the form logs no off reply', { options: WITH_ISAAC }, async ($, on) => {
  const { env, logs } = feedbackSession(on, { ISAAC_LAUNCH_MODE: 'omni' }, 1);

  await $.command.run({ command: 'smart-router', args: 'off' });
  const form = await $.ui.mount(FEEDBACK_PANE);
  await form.input({ key: 'reason', text: REASON });
  expect(logs.at(-1)).toContain('Could not turn Smart Router off');
  expect(logs).not.toContain('Smart Router is off');
  expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
  await form.unmount();
});


for (const skip of [undefined, '0', '1', 'true']) {
  test(`off skips Isaac feedback only with an explicit 1 (got ${skip})`, { options: WITH_ISAAC }, async ($, on) => {
    const { env, runs, panes } = feedbackSession(on);
    env.SKIP_ISAAC_FEEDBACK_TO_DISABLE_SMART_ROUTING = skip;
    const reply = await $.command.run({ command: 'smart-router', args: 'off' });
    if (skip === '1') {
      expect(reply.text).toBe('Smart Router is off');
      expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('0');
      expect(runs).toEqual([CLI_OFF]);
      expect(panes).toEqual([]);
    } else {
      expect(reply.text).toBeUndefined();
      expect(env.ENABLE_SMART_ROUTING_SUBAGENT_ONLY).toBe('1');
      expect(panes).toEqual(['smart-router-feedback']);
      expect(runs.some(argv => argv.includes('--disable-smart-routing'))).toBe(false);
    }
  });
}

test('an installed skill replaces the orchestrator advice with the routing guidance', { options: RECORDED }, async ($, on) => {
  setup(on);
  let installed = false;
  on('fs.read', ($, e) => ({ value: e.path === '/session/env.installed-skills.json' ? JSON.stringify({ installed, session_id: 'session-1', transcript: '/projects/p/session-1.jsonl' }) : '{}' }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  expect(await describe()).toContain('Delegate under the orchestrator.');
  installed = true;
  expect(await describe()).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
});

test('an unreadable or foreign installed-skill record keeps the orchestrator advice', { options: RECORDED }, async ($, on) => {
  setup(on);
  let record: string | Error = '{not json';
  on('fs.read', () => {
    if (record instanceof Error) throw record;
    return { value: record };
  });
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  // The malformed record is read before it is replaced, so the parse failure is what this checks.
  expect(await describe()).toContain('Delegate under the orchestrator.');
  record = new Error('record unreadable');
  expect(await describe()).toContain('Delegate under the orchestrator.');
  record = JSON.stringify({ installed: true, session_id: 'earlier-session', transcript: '/projects/p/earlier-session.jsonl' });
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a record reset to not installed restores the orchestrator advice', { options: RECORDED }, async ($, on) => {
  setup(on);
  let installed = true;
  on('fs.read', ($, e) => {
    if (!e.path.endsWith('.installed-skills.json')) return { value: '{}' };
    return { value: JSON.stringify({ installed, session_id: 'session-1', transcript: '/projects/p/session-1.jsonl' }) };
  });
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  expect(await describe()).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  installed = false;
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a step after the record changes refreshes the Agent description', { options: RECORDED }, async ($, on) => {
  setup(on);
  let installed = false;
  let invalidations = 0;
  on('fs.read', ($, e) => ({ value: e.path === '/session/env.installed-skills.json' ? JSON.stringify({ installed, session_id: 'session-1' }) : '{}' }));
  on('ui.invalidate', { event: 'tool.describe' }, () => { invalidations += 1; return { value: undefined }; });
  on('turn.step', async function* ($, e) {
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const step = async (turnId: string) => { await $.turn.step({ turnId, index: 0, messageCount: 1, model: 'claude-opus-4-8' }).next(); };
  await step('before');
  const before = invalidations;
  installed = true;
  await step('after');
  expect(invalidations).toBe(before + 1);
  await step('unchanged');
  expect(invalidations).toBe(before + 1);
});

test('a removed installed-skill record restores the orchestrator advice', { options: RECORDED }, async ($, on) => {
  setup(on);
  let present = true;
  on('fs.read', ($, e) => {
    if (!e.path.endsWith('.installed-skills.json')) return { value: '{}' };
    if (!present) throw new Error('no such record');
    return { value: JSON.stringify({ installed: true, session_id: 'session-1', transcript: '/projects/p/session-1.jsonl' }) };
  });
  on('tool.describe', ($, e) => ({ description: e.description }));
  const host = 'Native tool instructions and permissions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  expect(await describe()).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  present = false;
  expect(await describe()).toContain('Delegate under the orchestrator.');
});


const nativeMarkerName = 'orchestrator-turn-native-84097828fc31a8c8d29210df48901a85-prompt-1001';
const nativeMarkerEntry = (name = nativeMarkerName) => ({ name, kind: 'file' as const, size: 0, mtimeMs: 0, isLink: false });

test('a turn UG routed to native work drops the orchestrator advice without touching the session flag', { options: ORCHESTRATED }, async ($, on) => {
  const { env, writes } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  let marker = JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 });
  let missing = false;
  on('fs.read', ($, e) => {
    if (e.path !== `/controls/${nativeMarkerName}`) return { value: '{}' };
    return missing ? { deny: 'marker missing' } : { value: marker };
  });
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  await clock.set(1000);
  await $.prompt.submit({ text: 'do work' });
  const host = 'Host Agent tool instructions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  expect(await describe()).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  marker = '0';
  expect(await describe()).toContain('Delegate under the orchestrator.');
  missing = true;
  expect(await describe()).toContain('Delegate under the orchestrator.');
  expect(writes).not.toContain('ENABLE_SMART_ROUTER_ORCHESTRATOR');
});

test('a native-turn marker read beside a Windows-style session path still lands', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = 'C:\\controls\\session-env.json';
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  let readable = true;
  const paths: string[] = [];
  on('fs.read', ($, e) => {
    paths.push(e.path);
    if (!e.path.endsWith(`C:\\controls\\${nativeMarkerName}`)) return { value: '{}' };
    if (readable) return { value: JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 }) };
    throw new Error('marker unreadable');
  });
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  await clock.set(1000);
  await $.prompt.submit({ text: 'do work' });
  const host = 'Host Agent tool instructions.';
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: host })).description;
  const description = await describe();
  expect(paths.some(path => path.endsWith(`C:\\controls\\${nativeMarkerName}`))).toBe(true);
  expect(description).toBe(`${host}\n\n${ROUTING_GUIDANCE}`);
  readable = false;
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a stale native marker cannot suppress a later prompt or another session', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  let marker = JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 });
  on('fs.read', ($, e) => ({ value: e.path.endsWith(nativeMarkerName) ? marker : '{}' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: 'Host' })).description;
  await clock.set(1000);
  await $.prompt.submit({ text: 'same request' });
  expect(await describe()).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
  await clock.set(2000);
  await $.prompt.submit({ text: 'same request' });
  expect(await describe()).toContain('Delegate under the orchestrator.');
  marker = JSON.stringify({ session_id: 'other-session', written_at_ms: 2001 });
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('ending a session forgets the active native marker time', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  on('fs.read', ($, e) => ({ value: e.path.endsWith(nativeMarkerName) ? JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 }) : '{}' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('session.end', () => ({ sessionId: 'session-1' }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: 'Host' })).description;
  await clock.set(1000);
  await $.prompt.submit({ text: 'request' });
  expect(await describe()).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
  await $.session.end({ reason: 'clear', sessionId: 'session-1' });
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a queued prompt changes marker freshness only when its turn begins', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  on('fs.read', ($, e) => ({ value: e.path.endsWith(nativeMarkerName) ? JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 }) : '{}' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('ui.invalidate', () => ({ value: undefined }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'first') {
      await clock.set(2000);
      await $.prompt.submit({ text: 'queued request' });
    }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: 'Host' })).description;
  await clock.set(1000);
  await $.prompt.submit({ text: 'first request' });
  await $.turn.step({ turnId: 'first', index: 0, messageCount: 1, model: 'root' }).next();
  expect(await describe()).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
  await $.turn.step({ turnId: 'second', index: 0, messageCount: 1, model: 'root' }).next();
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a queued native marker cannot affect the current turn', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  let marker = '{}';
  on('fs.read', ($, e) => ({ value: e.path.endsWith(nativeMarkerName) ? marker : '{}' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('ui.invalidate', () => ({ value: undefined }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'first') {
      await clock.set(2000);
      await $.prompt.submit({ text: 'queued request' });
      marker = JSON.stringify({ session_id: 'session-1', written_at_ms: 2001 });
    }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: 'Host' })).description;
  await clock.set(1000);
  await $.prompt.submit({ text: 'first request' });
  await $.turn.step({ turnId: 'first', index: 0, messageCount: 1, model: 'root' }).next();
  expect(await describe()).toContain('Delegate under the orchestrator.');
  await $.turn.step({ turnId: 'second', index: 0, messageCount: 1, model: 'root' }).next();
  expect(await describe()).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
});

test('queued native turns retain distinct marker windows and clean the finished turn', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  const secondName = 'orchestrator-turn-native-84097828fc31a8c8d29210df48901a85-next-2001';
  const markers: Record<string, string> = {
    [nativeMarkerName]: JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 }),
  };
  let cleanup: readonly string[] = [];
  const windows: any[] = [];
  let firstWindowDone!: () => void;
  let secondWindowDone!: () => void;
  const firstWindow = new Promise<void>(resolve => { firstWindowDone = resolve; });
  const secondWindow = new Promise<void>(resolve => { secondWindowDone = resolve; });
  let finished!: () => void;
  const cleaned = new Promise<void>(resolve => { finished = resolve; });
  on('fs.list', () => ({ value: Object.keys(markers).map(name => nativeMarkerEntry(name)) }));
  on('fs.read', ($, e) => ({ value: markers[e.path.split('/').at(-1)!] ?? '{}' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('ui.invalidate', () => ({ value: undefined }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  on('process.run', ($, e) => {
    if (e.argv.includes('--record-native-window')) {
      const value = JSON.parse(e.init.stdin);
      windows.push(value);
      if (value.started_at_ms === 1000 && value.ends_before_ms === 2000) firstWindowDone();
      if (value.started_at_ms === 2000 && value.ends_before_ms === null) secondWindowDone();
    }
    if (e.argv.includes('--cleanup-native-markers-before')) { expect(e.init.timeoutMs).toBe(5000); cleanup = e.argv; finished(); }
    return { value: { exitCode: 0, stdout: '', stderr: '' } };
  });
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'first') {
      await clock.set(2000);
      await $.prompt.submit({ text: 'queued request' });
      markers[secondName] = JSON.stringify({ session_id: 'session-1', written_at_ms: 2001 });
    }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: 'Host' })).description;
  await clock.set(1000);
  await $.prompt.submit({ text: 'first request' });
  await $.turn.step({ turnId: 'first', index: 0, messageCount: 1, model: 'root' }).next();
  expect(await describe()).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
  await firstWindow;
  expect(windows.at(-1)).toEqual({ session_id: 'session-1', started_at_ms: 1000, ends_before_ms: 2000 });
  expect(windows.filter(window => window.started_at_ms === 1000 && window.ends_before_ms === null)).toHaveLength(1);
  delete markers[nativeMarkerName];
  expect(await describe()).toContain('Delegate under the orchestrator.');
  markers[nativeMarkerName] = JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 });
  await $.turn.complete({ answer: '', isAborted: false });
  await cleaned;
  expect(cleanup.at(-1)).toBe('2000');
  await $.turn.step({ turnId: 'second', index: 0, messageCount: 1, model: 'root' }).next();
  await secondWindow;
  expect(windows.at(-1)).toEqual({ session_id: 'session-1', started_at_ms: 2000, ends_before_ms: null });
  expect(await describe()).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
});

test('a fresh idle submission discards unused queued marker windows', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  const marker = JSON.stringify({ session_id: 'session-1', written_at_ms: 2101 });
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  on('fs.read', ($, e) => ({ value: e.path.endsWith(nativeMarkerName) ? marker : '{}' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('ui.invalidate', () => ({ value: undefined }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'first') {
      await clock.set(2000);
      await $.prompt.submit({ text: 'first queued' });
      await clock.set(2100);
      await $.prompt.submit({ text: 'second queued' });
    }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const step = async (turnId: string) => { await $.turn.step({ turnId, index: 0, messageCount: 1, model: 'root' }).next(); };
  await clock.set(1000);
  await $.prompt.submit({ text: 'first request' });
  await step('first');
  await step('merged');
  await $.turn.complete({ answer: '', isAborted: false });
  await clock.set(3000);
  await $.prompt.submit({ text: 'fresh request' });
  await step('fresh');
  expect((await $.tool.describe({ tool: 'Agent', description: 'Host' })).description).toContain('Delegate under the orchestrator.');
});

test('an unclocked queued prompt cannot reuse a native marker', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  let clockUnavailable = false;
  on('clock.now', () => clockUnavailable ? { deny: 'clock unavailable' } : { value: 1000 });
  on('fs.list', () => ({ value: [nativeMarkerEntry()] }));
  on('fs.read', ($, e) => ({ value: e.path.endsWith(nativeMarkerName) ? JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 }) : '{}' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('ui.invalidate', () => ({ value: undefined }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'first') {
      clockUnavailable = true;
      await $.prompt.submit({ text: 'queued request' });
      clockUnavailable = false;
    }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const describe = async () => (await $.tool.describe({ tool: 'Agent', description: 'Host' })).description;
  await $.prompt.submit({ text: 'first request' });
  await $.turn.step({ turnId: 'first', index: 0, messageCount: 1, model: 'root' }).next();
  expect(await describe()).toContain('Delegate under the orchestrator.');
  await $.turn.step({ turnId: 'second', index: 0, messageCount: 1, model: 'root' }).next();
  expect(await describe()).toContain('Delegate under the orchestrator.');
});

test('a queued completion notice retains the active native marker', { options: { ...ORCHESTRATED, ENABLE_SUBAGENT_MODEL_IN_MAIN_TUI: '1' } }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  let present = true;
  on('fs.list', () => ({ value: present ? [nativeMarkerEntry()] : [] }));
  on('fs.read', ($, e) => ({ value: e.path.endsWith(nativeMarkerName) ? JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 }) : '{}' }));
  on('session.model', () => ({ value: 'root' }));
  on('tool.check', () => ({ decision: 'ask' }));
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('ui.invalidate', () => ({ value: undefined }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  on('process.run', ($, e) => {
    if (e.argv.includes('--cleanup-native-markers-before')) present = false;
    return { value: { exitCode: 0, stdout: JSON.stringify({ model: 'sonnet', rationale: '' }), stderr: '' } };
  });
  on('turn.complete', () => ({ text: '' }));
  on('turn.step', async function* (_$, e) {
    if (e.turnId === 'first') {
      yield { kind: 'tool', index: 0, id: 'aux-spawn', name: 'Agent' };
      yield { kind: 'input', index: 0, json: JSON.stringify({ prompt: 'inspect', description: 'Inspect', subagent_type: 'worker' }) };
      yield { kind: 'stop', stopReason: 'tool_use', usage: null };
    }
    return { turnId: e.turnId, index: e.index, answer: 'done', toolUses: [], usage: null };
  });
  const drain = async (turnId: string) => { for await (const _ of $.turn.step({ turnId, index: 0, messageCount: 1, model: 'root' })) {} };
  await clock.set(1000);
  await $.prompt.submit({ text: 'first request' });
  await drain('first');
  await $.prompt.submit({ text: '<task-notification><task-id>task-1</task-id><tool-use-id>aux-spawn</tool-use-id>done</task-notification>' });
  await $.turn.complete({ answer: '', isAborted: false });
  await drain('notice');
  expect((await $.tool.describe({ tool: 'Agent', description: 'Host' })).description).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
});

test('a native marker scan does not read another session\'s files', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  const foreign = 'orchestrator-turn-native-5f711b23ee4fecbbb8e053b872bbda82-prompt-1001';
  const own = 'orchestrator-turn-native-84097828fc31a8c8d29210df48901a85-prompt-1001';
  const reads: string[] = [];
  on('fs.list', () => ({ value: [nativeMarkerEntry(foreign), nativeMarkerEntry(own)] }));
  on('fs.stat', () => ({ value: { kind: 'file', size: 0, mtimeMs: 0, isLink: false } }));
  on('fs.read', ($, e) => {
    reads.push(e.path);
    return { value: e.path.endsWith(foreign) ? JSON.stringify({ session_id: 'other-session', written_at_ms: 1001 }) : e.path.endsWith(own) ? JSON.stringify({ session_id: 'session-1', written_at_ms: 1001 }) : '{}' };
  });
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('tool.describe', ($, e) => ({ description: e.description }));
  await clock.set(1000);
  await $.prompt.submit({ text: 'request' });
  expect((await $.tool.describe({ tool: 'Agent', description: 'Host' })).description).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
  expect((await $.tool.describe({ tool: 'Agent', description: 'Host' })).description).toBe(`Host\n\n${ROUTING_GUIDANCE}`);
  expect(reads.some(path => path.endsWith(foreign))).toBe(false);
  expect(reads.filter(path => path.endsWith(own))).toHaveLength(1);
});

test('publishes the current prompt window for compaction', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  const writes: string[] = [];
  let done!: () => void;
  const published = new Promise<void>(resolve => { done = resolve; });
  on('fs.write', () => { throw new Error('mod must not write session files'); });
  on('process.run', ($, e) => { if (e.argv.includes('--record-native-window')) { expect(e.init.timeoutMs).toBe(5000); writes.push(e.init.stdin); done(); } return { value: { exitCode: 0, stdout: '', stderr: '' } }; });
  on('prompt.submit', ($, e) => ({ text: e.text }));
  await clock.set(1000);
  await $.prompt.submit({ text: 'request' });
  await published;
  expect(JSON.parse(writes[0])).toEqual({ session_id: 'session-1', started_at_ms: 1000, ends_before_ms: null });
});

test('a delayed older window write cannot replace a newer prompt window', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SESSION_ENV_FILE = '/controls/session-env.json';
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  let release!: () => void;
  let started!: () => void;
  const firstStarted = new Promise<void>(resolve => { started = resolve; });
  const firstRelease = new Promise<void>(resolve => { release = resolve; });
  let stored = '';
  let writes = 0;
  let secondDone!: () => void;
  const secondWritten = new Promise<void>(resolve => { secondDone = resolve; });
  on('process.run', async ($, e) => {
    writes += 1;
    if (writes === 1) { started(); await firstRelease; }
    stored = e.init.stdin;
    if (writes === 2) secondDone();
    return { value: { exitCode: 0, stdout: '', stderr: '' } };
  });
  on('prompt.submit', ($, e) => ({ text: e.text }));
  await clock.set(1000);
  const first = $.prompt.submit({ text: 'first request' });
  await firstStarted;
  await clock.set(2000);
  const second = $.prompt.submit({ text: 'second request' });
  await Promise.resolve();
  release();
  await Promise.all([first, second]);
  await secondWritten;
  expect(JSON.parse(stored).started_at_ms).toBe(2000);
});

test('a queued native window cannot be written under a new session', { options: ORCHESTRATED }, async ($, on) => {
  let session = 'old-session';
  let enter!: () => void;
  let release!: () => void;
  let resumed!: () => void;
  const resumedId = new Promise<void>(resolve => { resumed = resolve; });
  const entered = new Promise<void>(resolve => { enter = resolve; });
  const held = new Promise<void>(resolve => { release = resolve; });
  let first = true;
  const { env } = setup(on, { sessionId: async () => {
    if (first) { first = false; enter(); await held; resumed(); }
    return { value: session };
  } });
  const clock = mock.clock(on);
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  const writes: any[] = [];
  on('process.run', ($, e) => { if (e.argv.includes('--record-native-window')) writes.push(JSON.parse(e.init.stdin)); return { value: { exitCode: 0, stdout: '', stderr: '' } }; });
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('session.end', () => ({ sessionId: 'old-session' }));
  await clock.set(1000);
  await $.prompt.submit({ text: 'old request' });
  await entered;
  session = 'new-session';
  await $.session.end({ reason: 'clear', sessionId: 'old-session' });
  release();
  await resumedId;
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(writes).toEqual([]);
});

test('orchestration-off prompts do not publish a native window', { options: ORCHESTRATED }, async ($, on) => {
  const { env } = setup(on);
  const clock = mock.clock(on);
  env.UCODE_SMART_ROUTER_PYTHON = '/ug/python';
  env.ENABLE_SMART_ROUTER_ORCHESTRATOR = '0';
  const writes: string[] = [];
  on('process.run', ($, e) => { if (e.argv.includes('--record-native-window')) writes.push(e.init.stdin); return { value: { exitCode: 0, stdout: '', stderr: '' } }; });
  on('prompt.submit', ($, e) => ({ text: e.text }));
  on('turn.step', async function* ($, e) { return { turnId: e.turnId, index: e.index, answer: '', toolUses: [], usage: null }; });
  await clock.set(1000);
  await $.prompt.submit({ text: 'request' });
  await $.turn.step({ turnId: 'off', index: 0, messageCount: 1, model: 'root' }).next();
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(writes).toEqual([]);
});
