import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {mkdtempSync, rmSync, mkdirSync, readFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {createMaintenanceBarrier} from '../src/maintenance-barrier.js';
import {createStateManager as createRealStateManager} from '../src/state.js';
import {persistQueuedTurns} from '../src/shutdown-interrupts.js';

const hooks = ['SIGTERM', 'SIGINT', 'SIGHUP', 'unhandledRejection', 'uncaughtException'] as const;
const modules = ['config-paths', 'index', 'state', 'work-process-archive', 'feishu-outbound-cache',
  'restart-detect', 'relay-process-owner', 'relay-secrets'];
let root: string;
let originalArgv: string[];
let listeners: Map<string, Function[]>;
let events: string[];
let relay: any;
let state: any;
let restartMarker: ReturnType<typeof vi.fn>;
let exit: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.resetModules();
  vi.useFakeTimers();
  root = mkdtempSync(join(tmpdir(), 'relay-cli-shutdown-'));
  originalArgv = process.argv;
  process.argv = [process.execPath, '/isolated/cli.js'];
  listeners = new Map(hooks.map(name => [name, process.listeners(name)]));
  events = [];
  exit = vi.spyOn(process, 'exit').mockImplementation((() => undefined) as never);
  vi.spyOn(console, 'log').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
  relay = {
    prepareShutdown: vi.fn(() => { events.push('prepare'); }),
    drainBusySessions: vi.fn(async () => { events.push('drain'); return new Set(); }),
    notifyShutdown: vi.fn(async () => { events.push('notify'); }),
    stop: vi.fn(() => { events.push('stop'); }),
  };
  vi.doMock('../src/config-paths.js', () => ({resolveRelayDataDir: () => root}));
  vi.doMock('../src/index.js', () => ({startRelay: async () => relay}));
  state = {load() {}, flush: vi.fn(() => { events.push('flush'); }), dispose: vi.fn(() => { events.push('dispose'); })};
  vi.doMock('../src/state.js', () => ({createStateManager: () => state}));
  vi.doMock('../src/work-process-archive.js', () => ({enableWorkProcessArchive() {}}));
  vi.doMock('../src/feishu-outbound-cache.js', () => ({enableFeishuOutboundPersistence() {},
    flushFeishuOutboundCache() { events.push('outbox'); }}));
  restartMarker = vi.fn(() => { events.push('marker'); });
  vi.doMock('../src/restart-detect.js', () => ({detectRapidRestart: () => false, writeRestartMarker: restartMarker}));
  vi.doMock('../src/relay-process-owner.js', () => ({assertRelayStopped() {},
    removeOwnedRelayPid() { events.push('remove-pid'); }}));
  vi.doMock('../src/relay-secrets.js', () => ({loadRelaySecrets() {}}));
});

afterEach(() => {
  for (const name of hooks) {
    for (const listener of process.listeners(name)) {
      if (!listeners.get(name)!.includes(listener)) process.removeListener(name, listener as never);
    }
  }
  process.argv = originalArgv;
  for (const name of modules) vi.doUnmock(`../src/${name}.js`);
  vi.clearAllTimers();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.resetModules();
  rmSync(root, {recursive: true, force: true});
});

function handler(name: typeof hooks[number]): (...args: any[]) => void {
  const added = process.listeners(name).filter(listener => !listeners.get(name)!.includes(listener));
  expect(added).toHaveLength(1);
  return added[0] as (...args: any[]) => void;
}

describe('CLI mandatory shutdown custody through real registered process hooks', () => {
  it('keeps a marker failure before final confirmation retryable by the same signal without claiming an exit', async () => {
    restartMarker.mockImplementation(() => { events.push('marker'); throw new Error('shutdown marker unavailable'); });
    await import('../src/cli.js');
    handler('SIGTERM')();
    await vi.advanceTimersByTimeAsync(5000);
    expect(events).toEqual(['prepare', 'marker']);
    expect(relay.stop).not.toHaveBeenCalled();
    expect(exit).not.toHaveBeenCalled();
    expect(console.error).toHaveBeenCalledWith(expect.objectContaining({code: 'shutdown_intent_unavailable'}));
    expect(console.error).not.toHaveBeenCalledWith(expect.objectContaining({msg: expect.stringContaining('exiting nonzero')}));
    restartMarker.mockImplementation(() => { events.push('marker'); });
    handler('SIGTERM')();
    await vi.advanceTimersByTimeAsync(1000);
    expect(relay.prepareShutdown).toHaveBeenCalledTimes(3);
    expect(relay.notifyShutdown).toHaveBeenCalledTimes(1);
    expect(relay.stop).toHaveBeenCalledTimes(1);
    expect(exit).toHaveBeenCalledExactlyOnceWith(0);
  });

  it.each(['SIGTERM', 'SIGINT'] as const)('%s refuses before notification/stop and the same signal can retry', async signal => {
    let blocked = true;
    relay.prepareShutdown.mockImplementation(() => {
      events.push('prepare');
      if (blocked) throw new Error('strict custody write failed; owners remain quiesced');
    });
    await import('../src/cli.js');
    const request = handler(signal);
    request();
    await vi.advanceTimersByTimeAsync(5000);
    expect(events).toEqual(['prepare']);
    expect(exit).not.toHaveBeenCalled();
    expect(relay.notifyShutdown).not.toHaveBeenCalled();
    expect(relay.stop).not.toHaveBeenCalled();
    expect(handler(signal)).toBe(request); // on(), not an exhausted once() listener.

    blocked = false;
    request();
    await vi.advanceTimersByTimeAsync(0);
    expect(events).toEqual(['prepare', 'prepare', 'marker', 'drain', 'notify',
      'prepare', 'flush', 'outbox', 'stop', 'flush', 'dispose', 'remove-pid']);
    request();
    handler(signal === 'SIGTERM' ? 'SIGINT' : 'SIGTERM')();
    await vi.advanceTimersByTimeAsync(1000);
    expect(relay.prepareShutdown).toHaveBeenCalledTimes(3);
    expect(relay.stop).toHaveBeenCalledTimes(1);
    expect(exit).toHaveBeenCalledExactlyOnceWith(0);
  });

  it.each(['resolved', 'rejected', 'timeout'])('strict prepare precedes %s best-effort notification and services stop once', async result => {
    relay.notifyShutdown.mockImplementation(() => {
      events.push('notify');
      if (result === 'rejected') return Promise.reject(new Error('channel unavailable'));
      if (result === 'timeout') return new Promise(() => {});
      return Promise.resolve();
    });
    await import('../src/cli.js');
    handler('SIGTERM')();
    handler('SIGINT')(); // A concurrent signal must not create a second owner/stop.
    await vi.advanceTimersByTimeAsync(0);
    expect(events.slice(0, 4)).toEqual(['prepare', 'marker', 'drain', 'notify']);
    if (result === 'timeout') {
      expect(relay.stop).not.toHaveBeenCalled();
      await vi.advanceTimersByTimeAsync(3000);
    }
    expect(relay.stop).toHaveBeenCalledTimes(1);
    expect(relay.prepareShutdown).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1000);
    expect(exit).toHaveBeenCalledExactlyOnceWith(0);
  });

  it('does not bypass strict custody in the fatal process hook', async () => {
    relay.prepareShutdown.mockImplementation(() => { events.push('prepare'); throw new Error('strict write failed'); });
    await import('../src/cli.js');
    handler('uncaughtException')(new Error('isolated fatal fixture'));
    await vi.advanceTimersByTimeAsync(5000);
    expect(events.length).toBeGreaterThan(1);
    expect(events.every(event => event === 'prepare')).toBe(true);
    expect(relay.stop).not.toHaveBeenCalled();
    expect(exit).not.toHaveBeenCalled();
  });

  it('does not swallow a repeated strict preparation failure inside real shutdown notification', async () => {
    let blocked = true;
    relay.prepareShutdown.mockImplementation(() => {
      events.push('prepare');
      if (blocked && relay.prepareShutdown.mock.calls.length > 1) throw new Error('late inbound custody write failed');
    });
    // index.notifyShutdown really repeats strict preparation before notifying.
    relay.notifyShutdown.mockImplementation(async () => { events.push('notify'); relay.prepareShutdown(); });
    await import('../src/cli.js');
    handler('SIGTERM')();
    await vi.advanceTimersByTimeAsync(5000);
    expect(relay.stop).not.toHaveBeenCalled();
    expect(events).not.toContain('dispose');
    expect(exit).not.toHaveBeenCalled();
    blocked = false;
    handler('SIGTERM')();
    await vi.advanceTimersByTimeAsync(5000);
    expect(relay.stop).toHaveBeenCalledTimes(1);
    expect(exit).toHaveBeenCalledExactlyOnceWith(0);
  });

  it('retries a fatal strict failure within a bounded recovery window and exits nonzero only after confirmation', async () => {
    let blocked = true;
    relay.prepareShutdown.mockImplementation(() => { events.push('prepare'); if (blocked) throw new Error('strict write failed'); });
    await import('../src/cli.js');
    handler('uncaughtException')(new Error('isolated fatal fixture'));
    expect(relay.stop).not.toHaveBeenCalled();
    blocked = false;
    await vi.advanceTimersByTimeAsync(5000);
    expect(relay.stop).toHaveBeenCalledTimes(1);
    expect(exit).toHaveBeenCalledExactlyOnceWith(1);
  });

  it('retries the actual closed legacy sink after a late write failure and saves the original arrival exactly once', async () => {
    const file = join(root, 'original-turn-state.json');
    const actual = createRealStateManager(file);
    actual.load();
    actual.updateSession('u:a', {poolKey: 'u:a', agentId: 'a', runtime: 'cc', sessionId: 'old', status: 'active',
      lastActivity: 1, turnCount: 0});
    actual.flushStrict();
    const barrier = createMaintenanceBarrier();
    const receipt = vi.fn();
    relay.prepareShutdown.mockImplementation(() => {
      events.push('prepare');
      barrier.close(turn => { persistQueuedTurns(actual, [turn], Date.now()); actual.flushStrict(); });
    });
    relay.notifyShutdown.mockImplementation(async () => {
      events.push('notify');
      // A genuine rename-to-directory failure, after the initial strict close.
      rmSync(file); mkdirSync(file);
      await expect(barrier.admit('u:a', 'cc', {type: 'human', content: 'late original'},
        {seq: 42, owned: true, accepted: receipt})).rejects.toThrow();
      relay.prepareShutdown(); // The real notifyShutdown repeats this call.
    });
    try {
      await import('../src/cli.js');
      handler('SIGTERM')();
      await vi.advanceTimersByTimeAsync(5000);
      expect(relay.stop).not.toHaveBeenCalled();
      expect(barrier.status().unsecured).toBe(1);
      expect(receipt).toHaveBeenCalledTimes(1);
      expect(exit).not.toHaveBeenCalled();
      rmSync(file, {recursive: true}); // Repair the fixture storage, never production.
      handler('SIGTERM')();
      await vi.advanceTimersByTimeAsync(1000);
      expect(relay.stop).toHaveBeenCalledTimes(1);
      expect(relay.notifyShutdown).toHaveBeenCalledTimes(1);
      expect(barrier.status().unsecured).toBeUndefined();
      expect(JSON.parse(readFileSync(file, 'utf8')).sessions['u:a'].pendingMaintenanceTurns)
        .toEqual([expect.objectContaining({seq: 42, message: {type: 'human', content: 'late original'}})]);
      expect(receipt).toHaveBeenCalledTimes(1);
      expect(exit).toHaveBeenCalledExactlyOnceWith(0);
    } finally { actual.dispose(); }
  });

  it('bounds fatal custody retries, alerts the operator and preserves fatal exit across a later normal signal', async () => {
    let blocked = true;
    relay.prepareShutdown.mockImplementation(() => { events.push('prepare'); if (blocked) throw new Error('disk unavailable'); });
    await import('../src/cli.js');
    handler('uncaughtException')(new Error('fatal fixture'));
    await vi.advanceTimersByTimeAsync(30_000);
    const attempts = relay.prepareShutdown.mock.calls.length;
    expect(attempts).toBeGreaterThan(1);
    expect(console.error).toHaveBeenCalledWith(expect.objectContaining({level: 'fatal', code: 'fatal_shutdown_requires_operator'}));
    await vi.advanceTimersByTimeAsync(60_000);
    expect(relay.prepareShutdown).toHaveBeenCalledTimes(attempts);
    expect(relay.notifyShutdown).not.toHaveBeenCalled();
    expect(relay.stop).not.toHaveBeenCalled();
    expect(exit).not.toHaveBeenCalled();
    blocked = false;
    handler('SIGTERM')();
    await vi.advanceTimersByTimeAsync(1000);
    expect(relay.notifyShutdown).toHaveBeenCalledTimes(1);
    expect(relay.drainBusySessions).not.toHaveBeenCalled();
    expect(relay.stop).toHaveBeenCalledTimes(1);
    expect(exit).toHaveBeenCalledExactlyOnceWith(1);
  });

  it('does not repeat notifications while fatal final-custody retries remain blocked', async () => {
    let blocked = true;
    relay.prepareShutdown.mockImplementation(() => {
      events.push('prepare');
      if (blocked && relay.prepareShutdown.mock.calls.length > 1) throw new Error('late strict write failed');
    });
    await import('../src/cli.js');
    handler('uncaughtException')(new Error('fatal fixture'));
    await vi.advanceTimersByTimeAsync(5000);
    expect(relay.notifyShutdown).toHaveBeenCalledTimes(1);
    expect(relay.stop).not.toHaveBeenCalled();
    expect(exit).not.toHaveBeenCalled();
    blocked = false;
    await vi.advanceTimersByTimeAsync(2000);
    expect(relay.notifyShutdown).toHaveBeenCalledTimes(1);
    expect(relay.stop).toHaveBeenCalledTimes(1);
    expect(exit).toHaveBeenCalledExactlyOnceWith(1);
  });

  it.each(['flush', 'stop', 'dispose'])('exits nonzero within a bound when %s throws after final strict confirmation', async operation => {
    const target = operation === 'stop' ? relay.stop : state[operation];
    target.mockImplementation(() => { events.push(operation); throw new Error('cleanup failed'); });
    await import('../src/cli.js');
    handler('SIGTERM')();
    await vi.advanceTimersByTimeAsync(0);
    expect(relay.prepareShutdown).toHaveBeenCalledTimes(2);
    handler('SIGTERM')();
    await vi.advanceTimersByTimeAsync(1000);
    expect(target).toHaveBeenCalledTimes(1);
    expect(relay.prepareShutdown).toHaveBeenCalledTimes(2);
    expect(exit).toHaveBeenCalledExactlyOnceWith(1);
  });
});
