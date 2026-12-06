import { EventEmitter } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it, vi } from 'vitest';
import { createConversationRuntimeManager, type ConversationProcess, type ConversationRuntimeAdapter } from '../src/conversation-runtime.js';
import { createMaintenanceBarrier, type MaintenanceBarrierOptions } from '../src/maintenance-barrier.js';
import { rolloverNativeSession } from '../src/native-session-rollover.js';
import { createSwitchBarrierStore, switchBarrierPath } from '../src/switch-barrier.js';
import type { AgentConfig, PersistedSession, StateManager } from '../src/types.js';

function fixture(options: MaintenanceBarrierOptions = {}) {
  const poolKey = 'human:pulse', ref = 'a'.repeat(64);
  const state: PersistedSession = {
    poolKey, agentId: 'pulse', runtime: 'cc', sessionId: 'target',
    status: 'active', lastActivity: 1, turnCount: 0, maxTurns: 100,
    pendingNativeRollover: { ref, sourceSessionId: 'source', targetSessionId: 'target', runtime: 'cc' },
  };
  const stateManager = {
    getSession: () => state,
    updateSession: (_key: string, patch: Partial<PersistedSession>) => Object.assign(state, patch),
    flushStrict: vi.fn(),
  } as unknown as StateManager;
  const barrier = createMaintenanceBarrier(Date.now, { recordTurn: () => true, ...options });
  const events = new EventEmitter();
  const processes = new Map<string, ConversationProcess>();
  let bootstrapObserved = false, accepted = false;
  const send = vi.fn(async (tenantId: string) => {
    if (tenantId === poolKey) bootstrapObserved = true;
  });
  const adapter = {
    id: 'cc',
    spawn: vi.fn(async (config: { tenantId: string; sessionId: string }) => {
      const proc = {
        tenantId: config.tenantId, sessionId: config.sessionId, runtime: 'cc', state: 'ready',
        process: { pid: 102 }, lastActivity: 1, spawnedAt: 1, restartCount: 0, restartWindowStart: 1,
      } as ConversationProcess;
      processes.set(config.tenantId, proc);
      return proc;
    }),
    send,
    get: (key: string) => processes.get(key),
    getAll: () => [...processes.values()],
    getStatus: () => [],
    kill: vi.fn(async (key: string) => { processes.delete(key); }),
    killAll: vi.fn(async () => { processes.clear(); }),
    on: events.on.bind(events),
    emitShutdown: () => new Set<string>(),
    dispose: vi.fn(),
  } as unknown as ConversationRuntimeAdapter;
  const runtime = createConversationRuntimeManager({ barrier });
  runtime.register(adapter);
  const control = vi.fn(async (request: { stage: string }) => {
    if (request.stage === 'accept') accepted = true;
    return {
      status: 'read_only',
      session_handover: {
        ref, wi: 'wi_fixture', source_native_id: 'source', target_session_id: 'target',
        runtime: 'cc', prepared: true, accepted, target_session_exists: bootstrapObserved,
        target_bootstrap_observed: bootstrapObserved,
      },
    };
  });
  const input = {
    poolKey, runtime, stateManager, channel: 'telegram' as const, control,
    agent: { id: 'pulse', name: 'Pulse', emoji: 'P', workspace: '/workspace', runtime: 'cc' } as AgentConfig,
  };
  return { poolKey, state, barrier, runtime, adapter, send, input };
}

describe('native rollover during startup recovery', () => {
  it('dispatches the reserved successor bootstrap before startup recovery ends, then admits other agents', async () => {
    const f = fixture();
    const startResume = f.barrier.startupResume();
    await f.runtime.spawn({ tenantId: 'human:other', runtime: 'cc', workspace: '/workspace', sessionId: 'other' });
    const ordinary = f.runtime.send('human:other', { type: 'human', content: 'new human message' });
    let recovery!: Promise<unknown>;
    startResume(() => recovery = rolloverNativeSession(f.input));

    // Uses the actual runtime admission path and startup gate: the old code waits here forever.
    await vi.waitFor(() => expect(f.send).toHaveBeenCalledWith(f.poolKey, expect.anything(), expect.anything()), { timeout: 1000 });
    await recovery;
    await ordinary;
    expect(f.state.pendingNativeRollover).toBeUndefined();
    expect(f.send.mock.calls.map(([key]) => key)).toEqual([f.poolKey, 'human:other']);
    expect(f.barrier.status().queued).toEqual([]);
    f.runtime.dispose();
  });

  it('admits a rollover bootstrap during a non-startup onOpen recovery pass before normal waiting traffic', async () => {
    const f=fixture();
    await f.runtime.spawn({tenantId:'human:other',runtime:'cc',workspace:'/workspace',sessionId:'other'});
    const held=f.barrier.hold(60_000);
    if(!held.ok)throw new Error('hold refused');
    let recovery!:Promise<unknown>;
    f.barrier.onOpen(()=>recovery=rolloverNativeSession(f.input));
    const ordinary=f.runtime.send('human:other',{type:'human',content:'normal'});
    f.barrier.release(held.token);
    await vi.waitFor(()=>expect(f.send).toHaveBeenCalledWith(f.poolKey,expect.anything(),expect.anything()));
    await recovery;await ordinary;
    expect(f.send.mock.calls.map(([key])=>key)).toEqual([f.poolKey,'human:other']);
    f.runtime.dispose();
  });

  it('still holds the successor bootstrap while an actual maintenance hold is active', async () => {
    const f = fixture();
    const hold = f.barrier.hold(60_000);
    if (!hold.ok) throw new Error('hold refused');
    const recovery = rolloverNativeSession(f.input);
    await new Promise(resolve => setTimeout(resolve, 20));
    expect(f.adapter.spawn).not.toHaveBeenCalled();
    expect(f.send).not.toHaveBeenCalled();
    expect(f.state.pendingNativeRollover).toBeDefined();

    f.barrier.release(hold.token);
    await recovery;
    expect(f.send).toHaveBeenCalledOnce();
    expect(f.state.pendingNativeRollover).toBeUndefined();
    f.runtime.dispose();
  });

  it('does not bypass a durable switch barrier with the recovery bootstrap', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'relay-rollover-startup-'));
    const store = createSwitchBarrierStore(switchBarrierPath(dir));
    const f = fixture({ switchBarrier: store });
    const claim = { holder: 'test:deployer', transaction: 'rollover-test', token: 'a'.repeat(40) };
    try {
      expect(f.barrier.acquireSwitch({ ...claim, leaseMs: 60_000 }).ok).toBe(true);
      const recovery = rolloverNativeSession(f.input);
      await new Promise(resolve => setTimeout(resolve, 20));
      expect(f.adapter.spawn).not.toHaveBeenCalled();
      expect(f.send).not.toHaveBeenCalled();
      expect(store.release(claim).ok).toBe(true);
      await recovery;
      expect(f.send).toHaveBeenCalledOnce();
      expect(f.state.pendingNativeRollover).toBeUndefined();
    } finally {
      f.runtime.dispose();
      store.dispose();
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
