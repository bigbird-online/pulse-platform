/** One-time jobs (`schedule.at`): one run at the moment, then spent for good. */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
vi.mock('../src/owned-process.js', async () => ({
  spawnOwnedProcess: (await import('node:child_process')).spawn,
}));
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
import { AutomaticExecutionPaused, requireAutomatic } from '../src/automation-control.js';
import * as cronMod from 'node-cron';
import { canonicalScheduleZone, createScheduler, findLatestDueRun, jobConcurrency, loadableScheduleZone, loadJobs, validScheduleZone } from '../src/scheduler.js';
import type { ScheduledJob } from '../src/types.js';

const AT = '2026-11-25T00:30:00.000Z';
const BEFORE = '2026-11-25T00:29:30.000Z';
const OPTIONS = { missedRunReconcileIntervalMs: 30_000, missedRunLookbackMs: 3 * 3_600_000,
  runtimePolicy: { primary: 'cc' as const, fallbacks: [] } };
/** Reconciliation passes only at start: the one-time timer alone starts the moment. */
const TIMER_ONLY = { ...OPTIONS, missedRunReconcileIntervalMs: 24 * 3_600_000 };
let dir: string;

/** Move the clock; the runtime's model catalog must read as fresh at that time. */
function clock(moment: string): void {
  vi.setSystemTime(new Date(moment));
  fs.writeFileSync(process.env['PULSE_CODEX_MODELS_CACHE_PATH']!, JSON.stringify({ fetched_at: moment, models: [
    { slug: 'gpt-6-astra', visibility: 'list', supported_reasoning_levels: [{ effort: 'high' }, { effort: 'xhigh' }] },
    { slug: 'gpt-5.6-sol', visibility: 'list', supported_reasoning_levels: [{ effort: 'xhigh' }] },
    { slug: 'gpt-5.6-terra', visibility: 'list', supported_reasoning_levels: [{ effort: 'medium' }] }] }));
}

beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'relay-once-'));
  process.env['CRON_JOBS_STATE_PATH'] = path.join(dir, 'state.json');
  process.env['PULSE_CODEX_MODELS_CACHE_PATH'] = path.join(dir, 'models_cache.json');
  vi.useFakeTimers();
  clock(BEFORE);
  vi.spyOn(cronMod, 'schedule').mockReturnValue({ stop: vi.fn() } as unknown as ReturnType<typeof cronMod.schedule>);
  vi.mocked(spawn).mockReset();
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  delete process.env['CRON_JOBS_STATE_PATH'];
  delete process.env['PULSE_CODEX_MODELS_CACHE_PATH'];
  fs.rmSync(dir, { recursive: true, force: true });
});

function batch(overrides: Partial<ScheduledJob> = {}): ScheduledJob {
  return { id: 'ken-remind', name: '提醒', enabled: true, owner: 'ken', managedBy: 'agent',
    schedule: { at: AT, tz: 'Asia/Shanghai' },
    agent: { workspace: '/tmp', prompt: 'remind', timeout: 10, runtimePreference: ['cc'] },
    delivery: { mode: 'none' }, ...overrides };
}

function wake(): ScheduledJob {
  return batch({ wake: { workItemId: 'wi_20261022_664' }, delivery: { mode: 'none', to: '1000000001' },
    agent: { workspace: '/tmp', prompt: 'remind', gate: { command: '/fake/gate', skipExitCode: 3 } } });
}

/** Every spawned process ends at once: a wake gate hands over (or says why not), a batch runtime exits 0. */
function processesEnd(kind: 'wake' | 'batch', wakeOutput = 'WAKE_DELIVERED queued\n'): void {
  vi.mocked(spawn).mockImplementation(() => {
    const proc = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough(),
      stdin: new PassThrough(), pid: 4242, exitCode: null, kill: vi.fn() });
    setTimeout(() => {
      proc.stdout.push(kind === 'wake' ? wakeOutput : 'done\n');
      proc.stdout.push(null);
      proc.emit('exit', kind === 'wake' ? 3 : 0, null);
    }, 0);
    return proc as unknown as ReturnType<typeof spawn>;
  });
}

/** Batch processes that stay up until `end(i)` ends the i-th one spawned; `onSpawn` sees each start. */
function processesHold(onSpawn?: () => void): (index: number) => void {
  const procs: Array<EventEmitter & { stdout: PassThrough }> = [];
  vi.mocked(spawn).mockImplementation(() => {
    onSpawn?.();
    const proc = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough(),
      stdin: new PassThrough(), pid: 4242, exitCode: null, kill: vi.fn() });
    procs.push(proc);
    return proc as unknown as ReturnType<typeof spawn>;
  });
  return (index) => {
    const proc = procs[index]!;
    proc.stdout.push('done\n');
    proc.stdout.push(null);
    proc.emit('exit', 0, null);
  };
}

function configFile(jobs: ScheduledJob[]): string {
  const file = path.join(dir, 'cron-jobs.json');
  fs.writeFileSync(file, JSON.stringify({ version: 2, jobs }));
  return file;
}

function state(id = 'ken-remind'): NonNullable<ScheduledJob['_state']> {
  return JSON.parse(fs.readFileSync(process.env['CRON_JOBS_STATE_PATH']!, 'utf8')).jobs[id];
}

const bot = { api: { sendMessage: vi.fn(), sendDocument: vi.fn() } } as unknown as import('grammy').Bot;
const settle = async (ms: number): Promise<void> => { await vi.advanceTimersByTimeAsync(ms); await vi.advanceTimersByTimeAsync(300); };

describe('one-time jobs', () => {
  it('a batch job and a wake job each run once at their moment and never again, across reloads and restarts', async () => {
    for (const kind of ['batch', 'wake'] as const) {
      vi.mocked(spawn).mockReset();
      fs.rmSync(process.env['CRON_JOBS_STATE_PATH']!, { force: true });
      clock(BEFORE);
      processesEnd(kind);
      const file = configFile([kind === 'wake' ? wake() : batch()]);
      const scheduler = createScheduler(bot, file, OPTIONS);
      scheduler.start();
      await settle(29_000);
      expect(spawn).not.toHaveBeenCalled();
      expect(state().onceFiredFor).toBeUndefined();
      await settle(1_000);
      expect(spawn).toHaveBeenCalledTimes(1);
      expect(state()).toMatchObject({ onceFiredFor: AT, lastStatus: 'ok', lastResult: { scheduledFor: AT, status: 'ok' } });
      if (kind === 'wake') expect(state().lastResult).toMatchObject({ skipped: true });
      // Later reconciliation passes, a hot reload and a restart find the job spent.
      await settle(5 * 60_000);
      scheduler.reload();
      await settle(5 * 60_000);
      scheduler.stop();
      const restarted = createScheduler(bot, file, OPTIONS);
      restarted.start();
      await settle(5 * 60_000);
      restarted.stop();
      expect(spawn).toHaveBeenCalledTimes(1);
      expect(state()).toMatchObject({ onceFiredFor: AT, lastResult: { scheduledFor: AT } });
      expect(restarted.listJobs()[0]!.enabled).toBe(true);
    }
  });

  it('a moment missed while the scheduler was down is caught up once, inside the catch-up window only', async () => {
    processesEnd('batch');
    const file = configFile([batch(), batch({ id: 'ken-late', schedule: { at: '2026-11-25T05:00:00.000Z', tz: 'Asia/Shanghai' } })]);
    const first = createScheduler(bot, file, OPTIONS);
    first.start();
    first.stop();
    // Down from before the first moment until two hours after it.
    clock('2026-11-25T02:30:00.000Z');
    const second = createScheduler(bot, file, OPTIONS);
    second.start();
    await settle(1_000);
    expect(spawn).toHaveBeenCalledTimes(1);
    expect(state()).toMatchObject({ onceFiredFor: AT, lastResult: { scheduledFor: AT, status: 'ok' } });
    second.stop();
    // Down again until four hours after the second moment: beyond the three-hour window.
    clock('2026-11-25T09:00:00.000Z');
    const third = createScheduler(bot, file, OPTIONS);
    third.start();
    await settle(5 * 60_000);
    third.stop();
    expect(spawn).toHaveBeenCalledTimes(1);
    expect(state('ken-late').onceFiredFor).toBeUndefined();
  });

  it('a claim that reached disk is never run again after a crash', async () => {
    processesEnd('batch');
    const file = configFile([batch()]);
    const first = createScheduler(bot, file, OPTIONS);
    first.start();
    first.stop();
    // The process died right after claiming the run: the claim is all that is left.
    const saved = JSON.parse(fs.readFileSync(process.env['CRON_JOBS_STATE_PATH']!, 'utf8'));
    saved.jobs['ken-remind'].onceFiredFor = AT;
    fs.writeFileSync(process.env['CRON_JOBS_STATE_PATH']!, JSON.stringify(saved));
    clock('2026-11-25T00:31:00.000Z');
    const second = createScheduler(bot, file, OPTIONS);
    second.start();
    await settle(5 * 60_000);
    second.stop();
    expect(spawn).not.toHaveBeenCalled();
  });

  it('a moment that passed before the definition became active, or while disabled, is not run', async () => {
    processesEnd('batch');
    clock('2026-11-25T00:31:00.000Z');
    const scheduler = createScheduler(bot, configFile([batch()]), OPTIONS);
    scheduler.start();
    await settle(5 * 60_000);
    scheduler.stop();
    clock(BEFORE);
    const disabled = createScheduler(bot, configFile([batch({ enabled: false })]), OPTIONS);
    disabled.start();
    await settle(5 * 60_000);
    disabled.stop();
    expect(spawn).not.toHaveBeenCalled();
  });

  it('a moving moment re-arms a spent job', async () => {
    processesEnd('batch');
    const file = configFile([batch()]);
    const scheduler = createScheduler(bot, file, OPTIONS);
    scheduler.start();
    await settle(31_000);
    expect(spawn).toHaveBeenCalledTimes(1);
    const next = '2026-11-25T01:00:00.000Z';
    configFile([batch({ schedule: { at: next, tz: 'Asia/Shanghai' } })]);
    scheduler.reload();
    await settle(20 * 60_000);
    expect(spawn).toHaveBeenCalledTimes(1);
    await settle(10 * 60_000);
    scheduler.stop();
    expect(spawn).toHaveBeenCalledTimes(2);
    expect(state()).toMatchObject({ onceFiredFor: next, lastResult: { scheduledFor: next } });
  });

  it('the timer reads the wall clock when it fires: set back, it waits for the moment again', async () => {
    processesEnd('batch');
    const scheduler = createScheduler(bot, configFile([batch()]), TIMER_ONLY);
    scheduler.start();
    // The wall clock is set back half an hour before the 30-second timer fires.
    clock('2026-11-25T00:00:00.000Z');
    await settle(30_000);
    expect(spawn).not.toHaveBeenCalled();
    expect(state().onceFiredFor).toBeUndefined();
    await settle(30 * 60_000);
    scheduler.stop();
    expect(spawn).toHaveBeenCalledTimes(1);
    expect(state()).toMatchObject({ onceFiredFor: AT, lastResult: { scheduledFor: AT, trigger: 'cron' } });
  });

  it('the timer reads the wall clock when it fires: moved beyond the catch-up window, it claims nothing', async () => {
    processesEnd('batch');
    const scheduler = createScheduler(bot, configFile([batch()]), TIMER_ONLY);
    scheduler.start();
    // The wall clock jumps ahead; the timer fires four hours after the moment, beyond the three-hour window.
    clock('2026-11-25T04:29:30.000Z');
    await settle(30_000);
    scheduler.stop();
    expect(spawn).not.toHaveBeenCalled();
    expect(state().onceFiredFor).toBeUndefined();
  });

  it('the claim is on disk before the run starts', async () => {
    let claimed: unknown;
    const end = processesHold(() => { claimed = state().onceFiredFor; });
    const scheduler = createScheduler(bot, configFile([batch()]), OPTIONS);
    scheduler.start();
    await settle(31_000);
    expect(spawn).toHaveBeenCalledTimes(1);
    expect(claimed).toBe(AT);
    end(0);
    await settle(1_000);
    scheduler.stop();
  });

  it('a moment never starts while another run of the job is in flight, an old definition or moment included', async () => {
    const end = processesHold();
    // maxConcurrent 2 is read as 1 for a one-time job.
    const file = configFile([batch({ maxConcurrent: 2 })]);
    expect(jobConcurrency(batch({ maxConcurrent: 2 }))).toBe(1);
    const scheduler = createScheduler(bot, file, OPTIONS);
    scheduler.start();
    await settle(31_000);
    expect(spawn).toHaveBeenCalledTimes(1);
    // Moved to 00:35 while the 00:30 run still runs.
    const next = '2026-11-25T00:35:00.000Z';
    configFile([batch({ maxConcurrent: 2, schedule: { at: next, tz: 'Asia/Shanghai' } })]);
    scheduler.reload();
    const moved = state().definitionHash;
    await settle(6 * 60_000);
    // The new moment came and waits: nothing started, nothing claimed.
    expect(spawn).toHaveBeenCalledTimes(1);
    expect(state().onceFiredFor).toBe(AT);
    // The old run ends with its own receipt; reconciliation then starts the new moment once.
    end(0);
    await settle(1_000);
    expect(state().lastResult).toMatchObject({ scheduledFor: AT, status: 'ok' });
    expect(state().lastResult!.definitionHash).not.toBe(moved);
    await settle(30_000);
    expect(spawn).toHaveBeenCalledTimes(2);
    end(1);
    await settle(10 * 60_000);
    scheduler.stop();
    expect(spawn).toHaveBeenCalledTimes(2);
    expect(state()).toMatchObject({ definitionHash: moved, onceFiredFor: next,
      lastResult: { scheduledFor: next, definitionHash: moved, trigger: 'reconcile', status: 'ok' } });
  });

  it('a moment the maintenance barrier held back is started by reconciliation once the barrier lifts', async () => {
    processesEnd('batch');
    let held = true;
    const scheduler = createScheduler(bot, configFile([batch()]), { ...OPTIONS, admitScheduledRun: () => !held });
    scheduler.start();
    await settle(31_000);
    expect(spawn).not.toHaveBeenCalled();
    expect(state().onceFiredFor).toBeUndefined();
    held = false;
    await settle(30_000);
    await settle(5 * 60_000);
    scheduler.stop();
    expect(spawn).toHaveBeenCalledTimes(1);
    expect(state()).toMatchObject({ onceFiredFor: AT, lastResult: { scheduledFor: AT, trigger: 'reconcile', status: 'ok' } });
  });

  it('a scheduler without missed-run reconciliation loads no one-time job', async () => {
    processesEnd('batch');
    const recurring = batch({ id: 'ken-daily', schedule: { expr: '0 9 * * *', tz: 'Asia/Shanghai' } });
    const scheduler = createScheduler(bot, configFile([batch(), recurring]), { ...OPTIONS, reconcileMissedRuns: false });
    scheduler.start();
    expect(scheduler.listJobs().map(job => job.id)).toEqual(['ken-daily']);
    await settle(5 * 60_000);
    scheduler.stop();
    expect(spawn).not.toHaveBeenCalled();
  });

  it('refuses a manual or event run of a one-time job, before and after its moment', async () => {
    processesEnd('batch');
    const scheduler = createScheduler(bot, configFile([batch()]), OPTIONS);
    scheduler.start();
    for (const wait of [0, 31_000]) {
      await settle(wait);
      await expect(scheduler.runJob('ken-remind')).resolves.toMatchObject({ status: 'error', reasonCode: 'one_time_job',
        errorMessage: expect.stringContaining('edit schedule.at') });
      expect(scheduler.triggerJob('ken-remind')).toBe('disabled');
    }
    await settle(5 * 60_000);
    scheduler.stop();
    expect(spawn).toHaveBeenCalledTimes(1);
    expect(state()).toMatchObject({ onceFiredFor: AT, lastResult: { trigger: 'cron', scheduledFor: AT } });
  });

  it('a moment inside the catch-up window is owed up to its last instant, then never', () => {
    const job = { ...batch(), _state: { consecutiveErrors: 0 } };
    const floor = new Date('2026-11-25T00:00:00.000Z');
    const last = new Date('2026-11-25T03:30:00.000Z');
    expect(findLatestDueRun(job, last, floor, 3 * 3_600_000)?.toISOString()).toBe(AT);
    expect(findLatestDueRun(job, new Date(last.getTime() + 1), floor, 3 * 3_600_000)).toBeUndefined();
    expect(findLatestDueRun({ ...job, _state: { consecutiveErrors: 0, onceFiredFor: AT } }, last, floor, 3 * 3_600_000)).toBeUndefined();
  });

  it('a wake round keeps its reason code in the persisted receipt, handed over or not', async () => {
    for (const [output, expected] of [
      ['WAKE_DELIVERED duplicate\n', { reasonCode: 'wake_delivered', skipped: true, deliveryStatus: 'skipped' }],
      // Taken, but nobody confirmed that the turn started.
      ['WAKE_DELIVERED accepted\n', { reasonCode: 'wake_unknown', skipped: true, deliveryStatus: 'skipped' }],
      ['WAKE_NOT_DELIVERED not_hosted\n', { reasonCode: 'wake_not_delivered', skipped: true }],
      ['WAKE_UNKNOWN relay_no_answer\n', { reasonCode: 'wake_unknown', skipped: true, deliveryStatus: 'skipped' }],
    ] as const) {
      fs.rmSync(process.env['CRON_JOBS_STATE_PATH']!, { force: true });
      clock(BEFORE);
      processesEnd('wake', output);
      const scheduler = createScheduler(bot, configFile([wake()]), OPTIONS);
      scheduler.start();
      await settle(31_000);
      scheduler.stop();
      expect(state().lastResult, output).toMatchObject({ ...expected, trigger: 'cron', scheduledFor: AT });
    }
  });

  it('a round the execution permission held back keeps automatic_paused in its receipt and is not run again', async () => {
    processesEnd('batch');
    vi.mocked(requireAutomatic).mockImplementationOnce(() => { throw new AutomaticExecutionPaused('paused'); });
    const scheduler = createScheduler(bot, configFile([batch()]), OPTIONS);
    scheduler.start();
    await settle(31_000);
    await settle(5 * 60_000);
    scheduler.stop();
    expect(spawn).not.toHaveBeenCalled();
    expect(state()).toMatchObject({ onceFiredFor: AT,
      lastResult: { reasonCode: 'automatic_paused', skipped: true, trigger: 'cron', scheduledFor: AT } });
  });

  it('loads only a schedule of the right shape on a real calendar day, enabled or not', () => {
    const odd = [batch({ id: 'feb-30', schedule: { at: '2027-02-30T08:30:00.000Z', tz: 'UTC' } }),
      batch({ id: 'offset-24', schedule: { at: '2027-01-01T08:30:00+24:00', tz: 'UTC' } }),
      batch({ id: 'at-number', enabled: false, schedule: { at: 1764030600000, tz: 'UTC' } as never }),
      batch({ id: 'expr-number', enabled: false, schedule: { expr: 123, tz: 'UTC' } as never }),
      batch({ id: 'expr-invalid', enabled: false, schedule: { expr: '61 * * * *', tz: 'UTC' } as never }),
      batch({ id: 'not-object', enabled: false, schedule: '0 9 * * *' as never })];
    expect(loadJobs(configFile([batch(), ...odd])).map(job => job.id)).toEqual(['ken-remind']);
    for (const job of odd) {
      expect(() => loadJobs(configFile([batch(), job]), undefined, { strict: true }), job.id).toThrow(`Job "${job.id}" has`);
    }
  });

  it('loads a one-time definition and skips one with both kinds or an instant without offset', () => {
    const jobs = [batch(), batch({ id: 'both', schedule: { at: AT, expr: '30 8 25 11 *', tz: 'UTC' } as never }),
      batch({ id: 'no-offset', schedule: { at: '2026-11-25T08:30', tz: 'Asia/Shanghai' } })];
    expect(loadJobs(configFile(jobs)).map(job => job.id)).toEqual(['ken-remind']);
    expect(() => loadJobs(configFile(jobs), undefined, { strict: true })).toThrow('Job "both" has');
  });

  it('loads every zone Intl knows as schedule.tz, as before; a one-time schedule only with one', () => {
    const odd = [batch({ id: 'no-tz', schedule: { at: AT } as never }),
      batch({ id: 'unknown-zone', schedule: { expr: '0 9 * * *', tz: 'Mars/Olympus' } }),
      batch({ id: 'empty-zone', schedule: { at: AT, tz: '' } })];
    // Loading is lenient: every value Relay loaded before keeps loading, whatever a new write would take.
    const zones = ['Asia/Shanghai', 'Etc/GMT-8', 'Asia/Calcutta', 'Asia/Kolkata', 'Europe/Kyiv', 'US/Eastern', 'PST',
      'us/eastern', 'ASIA/KOLKATA', '+08:00', '-05:00', 'EST'];
    const fine = [batch(), ...zones.flatMap((tz, i) => [batch({ id: `once-${i}`, schedule: { at: AT, tz } }),
      batch({ id: `cron-${i}`, schedule: { expr: '0 9 * * *', tz } })])];
    expect(loadJobs(configFile([...fine, ...odd])).map(job => job.id)).toEqual(fine.map(job => job.id));
    expect(loadJobs(configFile(fine), undefined, { strict: true })).toHaveLength(fine.length);
    for (const job of odd) {
      expect(() => loadJobs(configFile([batch(), job]), undefined, { strict: true }), job.id).toThrow(`Job "${job.id}" has`);
    }
  });

  it('writes a zone only in the spelling shared with Stats and loads every zone it loaded before', () => {
    // Stats' reader is tested against the same names (test_automation ZoneContractTests).
    const names = ['PST', 'us/eastern', 'ASIA/KOLKATA', 'Asia/Calcutta', 'Asia/Shanghai', 'Asia/Kolkata', 'US/Eastern',
      'UTC', 'Etc/GMT-8', '+08:00', 'EST', 'GMT', 'PST8PDT', 'Mars/Olympus', ''];
    expect(Object.fromEntries(names.map(tz => [tz, loadableScheduleZone(tz)]))).toEqual({
      PST: true, 'us/eastern': true, 'ASIA/KOLKATA': true, 'Asia/Calcutta': true, 'Asia/Shanghai': true, 'Asia/Kolkata': true,
      'US/Eastern': true, UTC: true, 'Etc/GMT-8': true, '+08:00': true, EST: true, GMT: true, PST8PDT: true,
      'Mars/Olympus': false, '': false });
    // Which spelling of an alias Intl writes depends on its ICU; the names whose verdict does not are fixed here.
    expect(Object.fromEntries(['PST', 'us/eastern', 'ASIA/KOLKATA', 'Asia/Calcutta', 'Asia/Shanghai', 'UTC', 'Etc/GMT-8',
      '+08:00', 'EST', 'GMT', 'PST8PDT', 'Mars/Olympus', ''].map(tz => [tz, validScheduleZone(tz)]))).toEqual({
      PST: false, 'us/eastern': false, 'ASIA/KOLKATA': false, 'Asia/Calcutta': true, 'Asia/Shanghai': true, UTC: true,
      'Etc/GMT-8': true, '+08:00': false, EST: false, GMT: false, PST8PDT: false, 'Mars/Olympus': false, '': false });
    // An alias Intl writes another way is refused for a write; the canonical spelling it names is taken.
    const renamed = ['Asia/Kolkata', 'Asia/Calcutta', 'US/Eastern', 'Europe/Kyiv'].filter(tz => canonicalScheduleZone(tz) !== tz);
    expect(renamed).toContain('US/Eastern');
    for (const tz of renamed) {
      expect(validScheduleZone(tz), tz).toBe(false);
      expect(validScheduleZone(canonicalScheduleZone(tz)), tz).toBe(true);
    }
    expect(canonicalScheduleZone('PST')).toBe('America/Los_Angeles');
    expect(canonicalScheduleZone('+08:00')).toBeUndefined();
  });

  it('skips a one-time job with an event trigger, and refuses it under strict loading', () => {
    const inbox = batch({ id: 'ken-inbox-once', agent: { workspace: '/tmp', prompt: 'p', gate: { command: '/usr/bin/python3',
      args: ['-I', '/x/collab-inbox-gate.py', 'check', '--actor', 'ken'] } } });
    expect(loadJobs(configFile([batch(), inbox])).map(job => job.id)).toEqual(['ken-remind']);
    expect(() => loadJobs(configFile([batch(), inbox]), undefined, { strict: true }))
      .toThrow('Job "ken-inbox-once" has a one-time schedule and an event trigger');
    // The same gate on a recurring job is the inbox's own event trigger.
    expect(loadJobs(configFile([{ ...inbox, schedule: { expr: '*/30 * * * *', tz: 'UTC' } }])).map(job => job.id)).toEqual(['ken-inbox-once']);
  });
});
