import { describe, expect, it, vi } from 'vitest';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { EventDispatcher } from '@larksuiteoapi/node-sdk';
import { createFeishuBots } from '../src/channels/feishu.js';
import { createRouter } from '../src/router.js';
import { createStateManager } from '../src/state.js';
import { createMaintenanceBarrier } from '../src/maintenance-barrier.js';
import { createConversationRuntimeManager, type ConversationProcess, type ConversationRuntimeAdapter } from '../src/conversation-runtime.js';

const sdk = vi.hoisted(() => ({ dispatchers: new Map<string, EventDispatcher>(), replies: [] as string[] }));
vi.mock('@larksuiteoapi/node-sdk', async original => {
  const real = await original<typeof import('@larksuiteoapi/node-sdk')>();
  class Client {
    im = { message: { create: vi.fn(async (input: { data: { content: string } }) => {
      sdk.replies.push(input.data.content); return { code: 0, data: { message_id: 'reply' } };
    }) }, messageReaction: { create: vi.fn(async () => ({ code: 0 })), delete: vi.fn(async () => ({ code: 0 })) } };
  }
  class WSClient {
    constructor(private config: { appId: string }) {}
    start(input: { eventDispatcher: EventDispatcher }) { sdk.dispatchers.set(this.config.appId, input.eventDispatcher); }
    close() {}
  }
  return { ...real, default: { ...real.default, Client, WSClient } };
});

describe('Feishu recovery registration isolation', () => {
  it('keeps a failed enumeration bot intake durable, serves controls, and recovers the later bot', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'feishu-registration-')), configPath = join(dir, 'relay.json');
    const agent = (id: string) => ({ id, name: id, emoji: 'A', workspace: dir, runtime: 'cc', channel: 'feishu',
      sessionId: `${id}-session`, feishu: { appId: `app-${id}`, appSecret: 'fixture', sessionId: `${id}-session` } });
    writeFileSync(configPath, JSON.stringify({ users: [{ userId: 'u', feishuOpenId: 'ou_user', defaultAgent: 'amanda', agents: [agent('amanda'), agent('ken')] }] }));
    const state = createStateManager(join(dir, 'state.json')), barrier = createMaintenanceBarrier(), start = barrier.startupResumeByKey();
    const processes = new Map<string, ConversationProcess>(), sent: string[] = [];
    const adapter = { id: 'cc', spawn: vi.fn(async config => {
      const proc = { tenantId: config.tenantId, runtime: 'cc', sessionId: config.sessionId, state: 'ready', lastActivity: Date.now(),
        spawnedAt: Date.now(), restartCount: 0, restartWindowStart: Date.now() } as ConversationProcess;
      processes.set(config.tenantId, proc); return proc;
    }), send: vi.fn(async (_key, message) => { sent.push(String(message.content)); }),
      get: (key: string) => processes.get(key), getAll: () => [...processes.values()], getStatus: () => [],
      kill: vi.fn(async (key: string) => { processes.delete(key); }), killAll: vi.fn(async () => {}), on: vi.fn(),
      emitShutdown: () => new Set<string>(), dispose: vi.fn() } as ConversationRuntimeAdapter;
    const runtime = createConversationRuntimeManager({ barrier }); runtime.register(adapter);
    const bots = createFeishuBots({ pool: runtime, router: createRouter(configPath), stateManager: state, configPath });
    state.updateSession('u:ken', { poolKey: 'u:ken', agentId: 'ken', sessionId: 'ken-session', runtime: 'cc', status: 'active',
      lastActivity: Date.now(), turnCount: 0, maxTurns: 100,
      pendingMaintenanceTurns: [{ seq: 50, queuedAt: Date.now(), message: { type: 'human', content: 'Ken old pending' } }] });
    let iterator: ReturnType<typeof vi.spyOn> | undefined;
    try {
      await bots.start();
      // Fail the actual private bot mapping's enumeration before any key is available.
      const iterate = Map.prototype[Symbol.iterator];
      iterator = vi.spyOn(Map.prototype, Symbol.iterator).mockImplementation(function (this: Map<unknown, unknown>) {
        if (this.get('u:amanda') === 'ou_user') throw new Error('fixture enumeration failure');
        return iterate.call(this);
      });
      const tasks: Promise<void>[] = [];
      start(register => bots.registerResumed((key, operation, owner) => { const task = register(key, operation, owner); tasks.push(task); return task; }));
      iterator.mockRestore(); iterator = undefined;
      await Promise.all(tasks);
      expect(sent).toEqual(['Ken old pending']); expect(barrier.status().recovery?.discovering).toBe(false);
      const event = (id: string, text: string) => ({ schema: '2.0', header: { event_id: `ev-${id}`, event_type: 'im.message.receive_v1' },
        event: { message: { message_type: 'text', message_id: id, create_time: String(Date.now()), content: JSON.stringify({ text }) },
          sender: { sender_id: { open_id: 'ou_user' } } } });
      const dispatcher = sdk.dispatchers.get('app-amanda')!;
      await dispatcher.invoke(event('registration-blocked', 'must remain durable'), { needCheck: false });
      await vi.waitFor(() => expect(state.getChannelIntake('feishu:amanda')).toHaveLength(1));
      await dispatcher.invoke(event('registration-status', '/status'), { needCheck: false });
      await vi.waitFor(() => expect(sdk.replies.length).toBeGreaterThan(0));
      expect(sent).toEqual(['Ken old pending']);
      expect(adapter.spawn).toHaveBeenCalledTimes(1);
      expect(state.getChannelIntake('feishu:amanda')).toHaveLength(1);
    } finally {
      iterator?.mockRestore(); bots.stop(); runtime.dispose(); state.dispose();
      sdk.dispatchers.clear(); sdk.replies.length = 0; rmSync(dir, { recursive: true, force: true });
    }
  });
});
