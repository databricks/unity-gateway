import type {On} from 'claude-code';
import {register} from '../hooks/register.ts';

export const latch = () => {let open!: () => void; const wait = new Promise<void>(resolve => {open = () => resolve();}); return {open, wait};};

export async function directHooks(engine?: any) {
  const hooks: Record<string, any> = {}; register(((event: string, filter: any, handler: any) => {hooks[event] = handler ?? filter;}) as On);
  const start = {surface: 'terminal', isInteractive: true, cwd: '/work'} as const;
  await hooks['session.start'](engine ?? {env: {get: async () => undefined}, session: {version: async () => ({version: '2.1.325'})}}, start, async () => ({cwd: '/work'}));
  return hooks;
}
