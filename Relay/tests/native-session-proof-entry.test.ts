/** The native session proof names the conversation entry; the core never parses pool keys. */
import { describe, it, expect, vi, afterAll } from 'vitest';
import { mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const data = realpathSync(mkdtempSync(join(tmpdir(), 'relay-proof-')));
vi.mock('../src/managed-paths.js', () => ({ managedRelayPath: () => data }));
// The proof stamps process birth with `ps` on macOS, which a sandbox may refuse (EPERM); the stamp is not under test.
vi.mock('node:child_process', async (importOriginal) => {
  const actual = await importOriginal<typeof import('node:child_process')>();
  return { ...actual, execFileSync: ((file: string, ...rest: unknown[]) => file === 'ps'
    ? 'Mon Nov 30 12:00:00 2026\n'
    : (actual.execFileSync as (...args: unknown[]) => unknown)(file, ...rest)) as typeof actual.execFileSync };
});
vi.mock('../src/native-work-item-command.js', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../src/native-work-item-command.js')>()),
  nodeWorkItemCore: () => ({ python: '/usr/bin/python3', entrypoint: '/x/harness.pyz', extension: '/x/runtime/pi.mjs' }),
  // No kernel standing grants in this test.
  readStandingAccess: async () => new Map(),
}));
const { observeNativeSession, retainNativeConversation } = await import('../src/native-core-runtime.js');
const { conversationEntry } = await import('../src/conversation-address.js');
const { conversationLaunch } = await import('../src/conversation-launch.js');
const { createConversationRuntimeManager } = await import('../src/conversation-runtime.js');
const { createAgyConversationRuntime } = await import('../src/agy-conversation-runtime.js');

/** The retained records Relay keeps for agy conversations (native-core-runtime.ts). */
const retainedRecords = () => readdirSync(join(data, 'native-session-proofs')).filter((name) => name.startsWith('retained-'))
  .map((name) => JSON.parse(readFileSync(join(data, 'native-session-proofs', name), 'utf8')) as Record<string, unknown>);

/**
 * A stand-in runtime: records the entry a proof written while it starts would carry; fails on
 * request; holds a start until released when `hold` hands out a gate; keeps its event handlers.
 */
function probeRuntime(seen: string[], fail = () => false, hold: () => Promise<void> | undefined = () => undefined,
  handlers: Record<string, (...args: unknown[]) => void> = {}) {
  return { id: 'cc', spawn: async (config: { tenantId: string }) => {
    seen.push(conversationEntry(config.tenantId));
    await hold();
    if (fail()) throw new Error('spawn refused');
    return { tenantId: config.tenantId, runtime: 'cc', state: 'idle', sessionId: 's', lastActivity: 0,
      spawnedAt: 0, restartCount: 0, restartWindowStart: 0 };
  }, kill: async () => {}, killAll: async () => {}, on: (event: string, handler: (...args: unknown[]) => void) => { handlers[event] = handler; },
  get: () => undefined, getAll: () => [], getStatus: () => [] } as never;
}

function gate(): { promise: Promise<void>; open: () => void } {
  let open!: () => void;
  const promise = new Promise<void>((resolve) => { open = resolve; });
  return { promise, open };
}

const proof = () => JSON.parse(readFileSync(join(data, 'native-session-proofs', `${process.pid}.json`), 'utf8'));

describe('native session proof entry', () => {
  afterAll(() => rmSync(data, { recursive: true, force: true }));

  it('records Telegram, Feishu, or an unparsed Relay key', () => {
    observeNativeSession(process.pid, 'session-a', 'owner:pulse', 'cc');
    expect(proof()).toMatchObject({ tenant: 'owner:pulse', entry: 'telegram' });
    observeNativeSession(process.pid, 'session-b', 'owner:pulse:feishu', 'pi');
    expect(proof()).toMatchObject({ tenant: 'owner:pulse:feishu', entry: 'feishu' });
    observeNativeSession(process.pid, 'session-c', 'cron-job-key', 'cc');
    expect(proof()).toMatchObject({ tenant: 'cron-job-key', entry: 'relay' });
    observeNativeSession(process.pid, '8f0067ec-b62d-4ecf-bd95-04cae57649ac', 'owner:asobi', 'agy', 'relay-session');
    expect(proof()).toMatchObject({ runtime: 'agy', session_id: '8f0067ec-b62d-4ecf-bd95-04cae57649ac',
      allocation_id: 'relay-session', tenant: 'owner:asobi', entry: 'telegram' });
  });

  it('records Feishu for a Feishu-only Agent, whose Feishu conversation has the unscoped key, as agy resumes it', async () => {
    // bb on oracle-node-1: no Telegram bot, so Feishu uses `owner:bb` (conversation-address.ts).
    const conversation = '8f0067ec-b62d-4ecf-bd95-04cae57649ac';
    const agent = { id: 'bb', runtime: 'agy', workspace: data } as never;
    const session = { sessionId: 'relay-session', runtime: 'agy', agyConversation: { sessionId: 'relay-session', conversationId: conversation } };
    const launch = conversationLaunch({ poolKey: 'owner:bb', agent, session: session as never, channel: 'feishu', intent: 'recovery' });
    expect(launch.conversationEntry).toBe('feishu');
    expect(conversationEntry('owner:bb')).toBe('telegram');
    // The real agy runtime resuming a saved conversation retains it inside its spawn, before any turn.
    const agyBin = join(data, 'agy');
    writeFileSync(agyBin, '#!/bin/sh\n', { mode: 0o755 });
    const state = { getSession: () => session, updateSession: () => {}, flush: () => {}, flushStrict: () => {} } as never;
    const manager = createConversationRuntimeManager();
    manager.register(createAgyConversationRuntime({ agyBin, stateManager: state, logDirectory: join(data, 'logs') }));
    await manager.spawn(launch);
    expect(retainedRecords()).toEqual([expect.objectContaining({ tenant: 'owner:bb', session_id: conversation, entry: 'feishu' })]);
    observeNativeSession(process.pid, conversation, 'owner:bb', 'agy', 'relay-session');
    expect(proof()).toMatchObject({ tenant: 'owner:bb', entry: 'feishu' });
    await manager.kill('owner:bb');
  });

  it('keeps the channel only for the run launched with it: a failed launch restores, a kill forgets', async () => {
    const seen: string[] = [];
    let refuse = false;
    const manager = createConversationRuntimeManager();
    manager.register(probeRuntime(seen, () => refuse));
    const agent = { id: 'solo', runtime: 'cc', workspace: '/ws' } as never;
    const feishu = conversationLaunch({ poolKey: 'owner:solo', agent, channel: 'feishu', intent: 'inbound' });
    const telegram = conversationLaunch({ poolKey: 'owner:solo', agent, channel: 'telegram', intent: 'inbound' });

    await manager.spawn(feishu);
    expect(seen).toEqual(['feishu']);
    // A launch that fails leaves the live run's channel as it was.
    refuse = true;
    await expect(manager.spawn(telegram)).rejects.toThrow('spawn refused');
    expect(seen).toEqual(['feishu', 'telegram']);
    expect(conversationEntry('owner:solo')).toBe('feishu');
    // A failed first launch leaves nothing behind.
    await expect(manager.spawn(conversationLaunch({ poolKey: 'owner:other', agent, channel: 'feishu', intent: 'inbound' })))
      .rejects.toThrow('spawn refused');
    expect(conversationEntry('owner:other')).toBe('telegram');
    // Killed or reclaimed: the run's channel goes with it.
    await manager.kill('owner:solo');
    expect(conversationEntry('owner:solo')).toBe('telegram');
    refuse = false;
    await manager.spawn(feishu);
    expect(conversationEntry('owner:solo')).toBe('feishu');
    await manager.killAll();
    expect(conversationEntry('owner:solo')).toBe('telegram');
  });

  it('gives the entry back when a replacement launch is cancelled by key, never over a successor [wi_20261130_442]', async () => {
    const seen: string[] = [];
    let pending: ReturnType<typeof gate> | undefined;
    let refuse = false;
    const manager = createConversationRuntimeManager();
    manager.register(probeRuntime(seen, () => refuse, () => pending?.promise));
    const agent = { id: 'solo', runtime: 'cc', workspace: '/ws' } as never;
    const feishu = conversationLaunch({ poolKey: 'owner:cancel', agent, channel: 'feishu', intent: 'inbound' });
    const telegram = conversationLaunch({ poolKey: 'owner:cancel', agent, channel: 'telegram', intent: 'inbound' });
    await manager.spawn(feishu);
    expect(conversationEntry('owner:cancel')).toBe('feishu');

    // The unscoped Feishu run is live; a replacement starts, then recovery for the key cancels it.
    pending = gate();
    const replacement = manager.spawn(telegram);
    replacement.catch(() => {});
    await vi.waitFor(() => expect(seen).toEqual(['feishu', 'telegram']));
    const control = manager.beginRecoveryControl('owner:cancel');
    pending.open();
    await expect(replacement).rejects.toThrow('recovery_cancelled');
    expect(conversationEntry('owner:cancel')).toBe('feishu');
    await control.finish('ready');

    // A launch that fails or is cancelled after its successor started leaves the successor's entry.
    for (const end of ['failed', 'cancelled'] as const) {
      pending = gate();
      const stale = manager.spawn(feishu);
      stale.catch(() => {});
      await vi.waitFor(() => expect(seen.at(-1)).toBe('feishu'));
      const late = pending;
      pending = undefined;
      await manager.spawn(telegram);
      expect(conversationEntry('owner:cancel')).toBe('telegram');
      const cancel = end === 'cancelled' ? manager.beginRecoveryControl('owner:cancel') : undefined;
      refuse = end === 'failed';
      late.open();
      await expect(stale).rejects.toThrow(end === 'failed' ? 'spawn refused' : 'recovery_cancelled');
      refuse = false;
      expect(conversationEntry('owner:cancel')).toBe('telegram');
      await cancel?.finish('ready');
    }
    await manager.killAll();
  });

  it('drops the entry when the adapter reclaims the idle run, not a launch that followed it [wi_20261130_442]', async () => {
    const seen: string[] = [];
    const handlers: Record<string, (...args: unknown[]) => void> = {};
    let pending: ReturnType<typeof gate> | undefined;
    const manager = createConversationRuntimeManager();
    manager.register(probeRuntime(seen, () => false, () => pending?.promise, handlers));
    const agent = { id: 'solo', runtime: 'cc', workspace: '/ws' } as never;
    const feishu = conversationLaunch({ poolKey: 'owner:idle', agent, channel: 'feishu', intent: 'inbound' });
    await manager.spawn(feishu);
    expect(conversationEntry('owner:idle')).toBe('feishu');
    handlers['session-end']!('owner:idle', { type: 'idle-reclaimed' });
    expect(conversationEntry('owner:idle')).toBe('telegram');

    // The next launch holds its own entry; a second reclaim notice for the old run does not touch it.
    await manager.spawn(feishu);
    pending = gate();
    const next = manager.spawn(conversationLaunch({ poolKey: 'owner:idle', agent, channel: 'telegram', intent: 'inbound' }));
    await vi.waitFor(() => expect(seen).toHaveLength(3));
    handlers['session-end']!('owner:idle', { type: 'idle-reclaimed' });
    expect(conversationEntry('owner:idle')).toBe('telegram');
    pending.open();
    await next;
    expect(conversationEntry('owner:idle')).toBe('telegram');
    handlers['session-end']!('owner:idle', { type: 'idle-reclaimed' });
    expect(conversationEntry('owner:idle')).toBe('telegram');
    await manager.killAll();
  });
});
