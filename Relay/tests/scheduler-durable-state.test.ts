/**
 * The scheduler's durable state under interruption, for recurring and one-time
 * jobs alike: an interrupted state write, a subscription-limit retry cut short
 * by a restart, a queued run observed across a hot reload, and a local trial
 * run beside the resident scheduler, which never writes the state back.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
vi.mock('../src/owned-process.js', async () => ({
  spawnOwnedProcess: (await import('node:child_process')).spawn,
}));
vi.mock('node:fs', async (importOriginal) => {
  const actual = await importOriginal<typeof import('node:fs')>();
  return { ...actual, writeFileSync: vi.fn(actual.writeFileSync) };
});
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import * as fs from 'node:fs';
import * as path from 'node:path';
import * as os from 'node:os';

vi.mock('../src/automation-control.js', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/automation-control.js')>();
  return { ...actual, requireAutomatic: vi.fn() };
});
vi.mock('../src/native-core-runtime.js', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/native-core-runtime.js')>();
  return { ...actual, observeScheduledSession: vi.fn(() => undefined) };
});
vi.mock('../src/standing-access.js', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../src/standing-access.js')>();
  return { ...actual, standingAccessFor: vi.fn(async () => []) };
});
vi.mock('node:child_process', async (importOriginal) => {
  const actual = await importOriginal<typeof import('node:child_process')>();
  return { ...actual, spawn: vi.fn() };
});
import { spawn } from 'node:child_process';
import * as cronMod from 'node-cron';
import { createScheduler } from '../src/scheduler.js';
import { localRunScheduler } from '../src/relay-jobs.js';
import type { ScheduledJob } from '../src/types.js';

const AT = '2026-11-25T00:30:00.000Z';
const BEFORE = '2026-11-25T00:29:30.000Z';
const OPTIONS = { missedRunReconcileIntervalMs: 30_000, missedRunLookbackMs: 3 * 3_600_000,
  runtimePolicy: { primary: 'cc' as const, fallbacks: [] } };
/** 08:30 in Shanghai the limit resets at 09:00 (01:00Z); the retry is due two minutes later. */
const LIMIT = "You've hit your session limit · resets 9:00am (Asia/Shanghai)\n";
const KINDS = ['once', 'cron'] as const;
let dir: string;
let realWrite: typeof fs.writeFileSync;

function clock(moment: string): void {
  vi.setSystemTime(new Date(moment));
  realWrite(process.env['PULSE_CODEX_MODELS_CACHE_PATH']!, JSON.stringify({ fetched_at: moment, models: [
    { slug: 'gpt-6-astra', visibility: 'list', supported_reasoning_levels: [{ effort: 'high' }, { effort: 'xhigh' }] },
    { slug: 'gpt-5.6-sol', visibility: 'list', supported_reasoning_levels: [{ effort: 'xhigh' }] },
    { slug: 'gpt-5.6-terra', visibility: 'list', supported_reasoning_levels: [{ effort: 'medium' }] }] }));
}

beforeEach(async () => {
  realWrite = (await vi.importActual<typeof import('node:fs')>('node:fs')).writeFileSync;
  vi.mocked(fs.writeFileSync).mockImplementation(realWrite);
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-durable-'));
  process.env['CRON_JOBS_STATE_PATH'] = path.join(dir, 'state.json');
  process.env['PULSE_CODEX_MODELS_CACHE_PATH'] = path.join(dir, 'models_cache.json');
  vi.useFakeTimers();
  clock(BEFORE);
  // Recurring slots start only through reconciliation here: the path a restart relies on.
  vi.spyOn(cronMod, 'schedule').mockReturnValue({ stop: vi.fn() } as unknown as ReturnType<typeof cronMod.schedule>);
  vi.mocked(spawn).mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.mocked(fs.writeFileSync).mockImplementation(realWrite);
  vi.useRealTimers();
  delete process.env['CRON_JOBS_STATE_PATH'];
  delete process.env['PULSE_CODEX_MODELS_CACHE_PATH'];
  fs.rmSync(dir, { recursive: true, force: true });
});

function job(kind: 'once' | 'cron' | 'holder', overrides: Partial<ScheduledJob> = {}): ScheduledJob {
  const schedule = kind === 'once' ? { at: AT, tz: 'Asia/Shanghai' }
    : { expr: kind === 'cron' ? '30 0 * * *' : '0 9 * * *', tz: 'UTC' };
  return { id: `ken-${kind}`, name: kind, enabled: true, owner: 'ken', schedule,
    agent: { workspace: '/tmp', prompt: kind, timeout: 600, runtimePreference: ['cc'] },
    runtimeStrict: true, delivery: { mode: 'none' }, ...overrides } as ScheduledJob;
}

type Proc = EventEmitter & { stdout: PassThrough; stderr: PassThrough };

/**
 * Spawned processes in order. `script[i]` ends the i-th one at once: 'ok' exits
 * 0, 'limit' fails on the subscription limit; past the script a process stays
 * up until `end(i)`. `onSpawn` sees each start.
 */
function processes(script: Array<'ok' | 'limit'> = [], onSpawn?: () => void): (index: number) => void {
  const procs: Proc[] = [];
  vi.mocked(spawn).mockImplementation(() => {
    onSpawn?.();
    const proc = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough(),
      stdin: new PassThrough(), pid: 4242, exitCode: null, kill: vi.fn() }) as unknown as Proc;
    const index = procs.length;
    const step = script[index];
    procs.push(proc);
    if (step) setTimeout(() => end(index, step), 0);
    return proc as unknown as ReturnType<typeof spawn>;
  });
  function end(index: number, step: 'ok' | 'limit' = 'ok'): void {
    const proc = procs[index]!;
    if (step === 'limit') { proc.stderr.push(LIMIT); proc.stderr.push(null); proc.stdout.push(null); proc.emit('exit', 1, null); return; }
    proc.stdout.push('done\n');
    proc.stdout.push(null);
    proc.emit('exit', 0, null);
  }
  return index => end(index);
}

function configFile(jobs: ScheduledJob[]): string {
  const file = path.join(dir, 'cron-jobs.json');
  realWrite(file, JSON.stringify({ version: 2, jobs }));
  return file;
}

function snapshot(): Record<string, NonNullable<ScheduledJob['_state']>> {
  return JSON.parse(fs.readFileSync(process.env['CRON_JOBS_STATE_PATH']!, 'utf8')).jobs;
}

/** Every later state write dies halfway through, as if the process were killed mid-write. */
function killStateWrites(): void {
  vi.mocked(fs.writeFileSync).mockImplementation(((file: fs.PathOrFileDescriptor, data: string | NodeJS.ArrayBufferView, options?: fs.WriteFileOptions) => {
    if (typeof file === 'string' && path.dirname(file) === dir && path.basename(file).startsWith('state.json')) {
      realWrite(file, String(data).slice(0, 40));
      throw new Error('killed during the write');
    }
    return realWrite(file, data, options);
  }) as typeof fs.writeFileSync);
}

function restoreStateWrites(): void {
  vi.mocked(fs.writeFileSync).mockImplementation(realWrite);
}

const bot = { api: { sendMessage: vi.fn(), sendDocument: vi.fn() } } as unknown as import('grammy').Bot;
const settle = async (ms: number): Promise<void> => { await vi.advanceTimersByTimeAsync(ms); await vi.advanceTimersByTimeAsync(300); };

describe('durable scheduler state', () => {
  it('a state write killed halfway keeps the last snapshot, so a recurring slot and a one-time moment are still caught up', async () => {
    processes(['ok', 'ok']);
    const file = configFile([job('once'), job('cron', { schedule: { expr: '45 0 * * *', tz: 'UTC' } })]);
    const first = createScheduler(bot, file, OPTIONS);
    first.start();
    const before = snapshot();
    // The one-time claim at 00:30 is the write the process dies in.
    killStateWrites();
    await settle(31_000);
    first.stop();
    expect(spawn).not.toHaveBeenCalled();
    restoreStateWrites();
    expect(snapshot()).toEqual(before);
    expect(fs.readdirSync(dir).filter(name => name.startsWith('state.json'))).toEqual(['state.json']);
    // Back at 00:50: both activations survived, so the moment and the 00:45 slot are owed.
    clock('2026-11-25T00:50:00.000Z');
    const second = createScheduler(bot, file, OPTIONS);
    second.start();
    await settle(60_000);
    second.stop();
    const after = snapshot();
    expect(spawn).toHaveBeenCalledTimes(2);
    expect(after['ken-once']).toMatchObject({ activatedAt: before['ken-once']!.activatedAt, onceFiredFor: AT,
      lastResult: { scheduledFor: AT, trigger: 'reconcile', status: 'ok' } });
    expect(after['ken-cron']).toMatchObject({ activatedAt: before['ken-cron']!.activatedAt,
      lastResult: { scheduledFor: '2026-11-25T00:45:00.000Z', trigger: 'reconcile', status: 'ok' } });
  });

  it('a retry after the subscription limit is claimed on disk before it starts and never started twice, recurring or one-time', async () => {
    for (const kind of KINDS) {
      vi.mocked(spawn).mockReset();
      restoreStateWrites();
      fs.rmSync(process.env['CRON_JOBS_STATE_PATH']!, { force: true });
      clock(BEFORE);
      let claim: unknown;
      processes(['limit'], () => { claim = snapshot()[`ken-${kind}`]?.quotaRetries; });
      const file = configFile([job(kind)]);
      const first = createScheduler(bot, file, OPTIONS);
      first.start();
      await settle(31_000);
      expect(spawn).toHaveBeenCalledTimes(1);
      expect(snapshot()[`ken-${kind}`]).toMatchObject({ lastResult: { scheduledFor: AT, deferred: true },
        quotaRetries: [{ scheduledFor: AT, attempts: 1 }] });
      expect(snapshot()[`ken-${kind}`]!.quotaRetries![0]).not.toHaveProperty('startedAttempt');
      // A claim that cannot be written starts nothing; the next pass starts the retry once writes work.
      clock('2026-11-25T01:02:00.000Z');
      killStateWrites();
      await settle(30_000);
      expect(spawn).toHaveBeenCalledTimes(1);
      restoreStateWrites();
      await settle(30_000);
      expect(spawn).toHaveBeenCalledTimes(2);
      expect(claim).toEqual([expect.objectContaining({ scheduledFor: AT, attempts: 1, startedAttempt: 1 })]);
      // Relay dies while the retry runs, before its final receipt; the restart never starts it again.
      first.stop();
      const second = createScheduler(bot, file, OPTIONS);
      second.start();
      await settle(10 * 60_000);
      second.stop();
      expect(spawn).toHaveBeenCalledTimes(2);
      // The slot is no longer planned to run again: its receipt says so.
      expect(snapshot()[`ken-${kind}`]!.quotaRetries).toBeUndefined();
      expect(snapshot()[`ken-${kind}`]!.lastResult).toMatchObject({ scheduledFor: AT, status: 'error', deferred: false });
      expect(snapshot()[`ken-${kind}`]!.unresolvedResults).toEqual([expect.objectContaining({ scheduledFor: AT, deferred: false })]);
    }
  });

  it('a run queued across a hot reload is recorded running once it starts, recurring or one-time', async () => {
    for (const kind of KINDS) {
      vi.mocked(spawn).mockReset();
      restoreStateWrites();
      fs.rmSync(process.env['CRON_JOBS_STATE_PATH']!, { force: true });
      clock(BEFORE);
      const end = processes();
      const file = configFile([job('holder'), job(kind)]);
      const scheduler = createScheduler(bot, file, OPTIONS);
      scheduler.start();
      const holding = scheduler.runJob('ken-holder');
      await settle(1_000);
      expect(spawn).toHaveBeenCalledTimes(1);
      // The slot comes while the shared workspace is busy: the run waits in the queue.
      await settle(30_000);
      expect(snapshot()[`ken-${kind}`]!.currentRun).toMatchObject({ phase: 'queued', scheduledFor: AT });
      scheduler.reload();
      expect(snapshot()[`ken-${kind}`]!.currentRun).toMatchObject({ phase: 'queued', scheduledFor: AT });
      end(0);
      await holding;
      await settle(1_000);
      expect(spawn).toHaveBeenCalledTimes(2);
      expect(snapshot()[`ken-${kind}`]!.currentRun).toMatchObject({ phase: 'running', scheduledFor: AT });
      end(1);
      await settle(1_000);
      scheduler.stop();
      expect(snapshot()[`ken-${kind}`]!.currentRun).toBeUndefined();
      expect(snapshot()[`ken-${kind}`]!.lastResult).toMatchObject({ scheduledFor: AT, status: 'ok' });
    }
  });

  it('a local trial run that read the state before the resident claims never writes it back, so a restart keeps every claim', async () => {
    const end = processes(['limit', 'limit']);
    const file = configFile([job('once', { agent: { workspace: '/tmp/once', prompt: 'once', timeout: 600, runtimePreference: ['cc'] } }),
      job('cron', { agent: { workspace: '/tmp/cron', prompt: 'cron', timeout: 600, runtimePreference: ['cc'] } }),
      job('holder', { agent: { workspace: '/tmp/trial', prompt: 'trial', timeout: 600, runtimePreference: ['cc'] } })]);
    const resident = createScheduler(bot, file, OPTIONS);
    resident.start();
    // `relay-jobs run --local` reads the state now, before any claim exists.
    const trial = localRunScheduler(file, { runtimePolicy: OPTIONS.runtimePolicy });
    trial.start();
    // 00:30: the resident claims the one-time moment and runs both jobs; both hit the limit.
    await settle(31_000);
    await settle(1_000);
    expect(spawn).toHaveBeenCalledTimes(2);
    expect(snapshot()['ken-once']!.onceFiredFor).toBe(AT);
    // 01:02: the resident claims both retries on disk and starts them; they are still running.
    clock('2026-11-25T01:02:00.000Z');
    await settle(30_000);
    expect(spawn).toHaveBeenCalledTimes(4);
    const claimed = snapshot();
    for (const kind of KINDS) {
      expect(claimed[`ken-${kind}`]!.quotaRetries, kind).toEqual([expect.objectContaining({ scheduledFor: AT, startedAttempt: 1 })]);
    }
    // The trial runs another job to its end; the state on disk stays the resident's, untouched.
    const trialRun = trial.runJob('ken-holder');
    await settle(1_000);
    expect(spawn).toHaveBeenCalledTimes(5);
    end(4);
    expect((await trialRun).status).toBe('ok');
    await settle(1_000);
    trial.stop();
    expect(snapshot()).toEqual(claimed);
    // The resident dies before its next write; the restart neither repeats the moment nor restarts a retry.
    resident.stop();
    clock('2026-11-25T01:05:00.000Z');
    const restarted = createScheduler(bot, file, OPTIONS);
    restarted.start();
    await settle(10 * 60_000);
    restarted.stop();
    expect(spawn).toHaveBeenCalledTimes(5);
    expect(snapshot()['ken-once']!.onceFiredFor).toBe(AT);
    for (const kind of KINDS) {
      expect(snapshot()[`ken-${kind}`]!.quotaRetries, kind).toBeUndefined();
      expect(snapshot()[`ken-${kind}`]!.lastResult, kind).toMatchObject({ scheduledFor: AT, status: 'error', deferred: false });
    }
  });

  it('an upgrade keeps jobs whose zones a new write refuses, with their receipts and planned retries, on cold start and reload', async () => {
    processes();
    const zones = ['Asia/Kolkata', 'Europe/Kyiv', 'US/Eastern', 'PST'];
    const legacy = zones.map((tz, i) => job('cron', { id: `ken-zone-${i}`, schedule: { expr: '0 9 * * *', tz } }));
    const file = configFile(legacy);
    // State an earlier Relay wrote: a receipt, an owed failure and a retry planned after the limit.
    const first = createScheduler(bot, file, OPTIONS);
    first.start();
    first.stop();
    const activated = snapshot();
    const written = Object.fromEntries(legacy.map(({ id }) => {
      const receipt = { runId: `run-${id}`, definitionHash: activated[id]!.definitionHash, scheduledFor: '2026-11-24T01:00:00.000Z',
        startedAt: '2026-11-24T01:00:01.000Z', finishedAt: '2026-11-24T01:01:00.000Z', status: 'error', deferred: true };
      return [id, { ...activated[id], lastResult: receipt, unresolvedResults: [receipt],
        quotaRetries: [{ scheduledFor: '2026-11-24T01:00:00.000Z', definitionHash: activated[id]!.definitionHash, attempts: 1,
          notBefore: '2026-11-26T01:00:00.000Z' }] }];
    }));
    realWrite(process.env['CRON_JOBS_STATE_PATH']!, JSON.stringify({ version: 1, jobs: written }));
    const scheduler = createScheduler(bot, file, OPTIONS);
    scheduler.start();
    expect(scheduler.listJobs().map(j => j.id)).toEqual(legacy.map(j => j.id));
    expect(snapshot()).toEqual(written);
    scheduler.reload();
    expect(scheduler.listJobs().map(j => j.id)).toEqual(legacy.map(j => j.id));
    expect(snapshot()).toEqual(written);
    scheduler.stop();
    expect(spawn).not.toHaveBeenCalled();
  });
});
