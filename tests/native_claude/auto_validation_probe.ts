import type { EngineInterface, Register } from 'claude-code';

async function gate($: EngineInterface, name: string): Promise<void> {
  if (!await $.fs.exists(`${$.plugin.root}/pause-${name}`)) return;
  await $.fs.write(`${$.plugin.root}/entered-${name}`, JSON.stringify({model: await $.session.model()}));
  for (let tick = 0; tick < 1000; tick++) {
    if (await $.fs.exists(`${$.plugin.root}/release-${name}`)) return;
    await new Promise(resolve => setTimeout(resolve, 10));
  }
  throw new Error(`Auto test gate timed out: ${name}`);
}

export const register: Register = (on) => {
  const panes = new Set<string>();
  const seats = new Set<string>();
  let inspection = '';
  let offRequested = false;
  on('fs.read', async ($, event, next) => {
    const result = await next(event);
    if (event.path.endsWith('.validation.json') && result.value === '1') {
      await $.fs.write(`${$.plugin.root}/watcher-consumed`, '');
    }
    return result;
  });
  on('session.start', async ($, event, next) => {
    await $.command.register({name: 'auto-validation-auto', description: 'Exercise Auto', immediate: true});
    $.clock.every(25, async () => {
      if (!offRequested && await $.fs.exists(`${$.plugin.root}/request-off`)) {
        offRequested = true;
        let result: unknown;
        try { result = await $.command.run({command:'smart-router', args:'off'}); }
        catch (error) { result = {error: String(error)}; }
        await $.fs.write(`${$.plugin.root}/off-result.json`, JSON.stringify(result ?? {}));
      }
      if (!await $.fs.exists(`${$.plugin.root}/inspect`)) return;
      const request = await $.fs.read(`${$.plugin.root}/inspect`);
      if (inspection === request) return;
      inspection = request;
      await $.fs.write(`${$.plugin.root}/state-${request}.json`, JSON.stringify({
        model: await $.session.model(), panes: [...panes], seats: [...seats], autoPanes,
      }));
    });
    return next(event);
  });
  on('command.run', {command: 'auto-validation-auto'}, ($) => {
    $.clock.after(0, async () => {
      await $.command.run({command: 'auto', args: ''});
      await $.fs.write(`${$.plugin.root}/auto-dispatched`, '');
    });
    return {text: ''};
  });
  let sequence = 0;
  let autoPanes = 0;
  let restored = false;
  on('command.run', {command: 'model'}, async ($, event, next) => {
    if (event.args === 'claude-sonnet-4-6' && event.origin.kind === 'plugin'
      && event.origin.name === 'ug-smart-router') {
      await $.fs.write(`${$.plugin.root}/fallback-request.json`, JSON.stringify({
        model: event.args, origin: event.origin,
      }));
    }
    if (event.args === 'ug-auto-probe-sonnet' && event.origin.kind === 'plugin'
      && event.origin.name === 'ug-smart-router') await gate($, 'restore');
    return next(event);
  });
  on('classic.PreModelSwitch', async ($, event, next) => {
    if (event.to_model === 'claude-sonnet-4-6'
      && await $.fs.exists(`${$.plugin.root}/block-fallback`)) {
      return {permissionDecision: 'deny', reason: 'Controlled native fallback rejection'};
    }
    if (event.to_model === 'ug-auto-probe-sonnet'
      && await $.fs.exists(`${$.plugin.root}/skip-auto-guard`)) {
      await $.fs.write(`${$.plugin.root}/auto-guard-skipped`, '');
      return {};
    }
    return next(event);
  });
  on('process.run', async ($, event, next) => {
    if (event.argv.includes('--disable-smart-routing')) await gate($, 'off');
    return next(event);
  });
  on('ui.open', async ($, event, next) => {
    if (event.id === 'auto-models') autoPanes++;
    if (restored && event.id === 'auto-main') {
      await gate($, 'feedback');
      if (await $.fs.exists(`${$.plugin.root}/refuse-feedback`)) return {value: {isPlaced: false}};
    }
    const result = await next(event);
    if (result.value.isPlaced) {
      panes.add(event.id);
      seats.add(event.id);
    }
    return result;
  });
  on('ui.close', async ($, event, next) => {
    const result = await next(event);
    panes.delete(event.id);
    return result;
  });
  on('ui.toast', async ($, event, next) => {
    await $.fs.write(`${$.plugin.root}/toast.json`, JSON.stringify(event));
    return next(event);
  });
  on('session.append', { door: 'command' }, async ($, event, next) => {
    const result = await next(event);
    const model = await $.session.model();
    if (model === 'ug-auto-probe-sonnet' && event.origin.kind === 'plugin'
      && event.origin.name === 'ug-smart-router') restored = true;
    await $.fs.write(`${$.plugin.root}/confirmation-${++sequence}.json`, JSON.stringify({
      model, origin: event.origin, content: event.message.content, autoPanes,
      feedback: await $.env.get('ISAAC_SMART_ROUTER_FEEDBACK'),
    }));
    return result;
  });
};
