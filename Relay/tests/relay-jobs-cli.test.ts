import { afterEach, describe, expect, it, vi } from 'vitest';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, type IncomingHttpHeaders, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const tempDirs: string[] = [];
const servers: Server[] = [];

afterEach(async () => {
  for (const server of servers.splice(0)) await new Promise(resolve => server.close(resolve));
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.resetModules();
  for (const dir of tempDirs.splice(0)) rmSync(dir, { recursive: true, force: true });
});

describe('relay-jobs writes', () => {
  it('state that the resident Relay has not adopted the change and never signal a PID', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'relay-jobs-cli-'));
    tempDirs.push(dir);
    const cronPath = join(dir, 'cron-jobs.json');
    vi.stubEnv('PULSE_RELAY_PATHS', undefined);
    vi.stubEnv('CRON_JOBS_PATH', cronPath);
    vi.stubEnv('CRON_JOBS_STATE_PATH', join(dir, 'cron-jobs-state.json'));
    vi.stubEnv('HOME', dir);
    const kill = vi.spyOn(process, 'kill');
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    vi.spyOn(console, 'log').mockImplementation(() => undefined);
    const { main, ADOPTION_NOTICE } = await import('../src/relay-jobs.js');

    expect(await main(['add', '--cron', '0 9 * * *', '--prompt', 'fixture', '--owner', 'fixture'])).toBe(0);
    const id = JSON.parse(readFileSync(cronPath, 'utf-8')).jobs[0].id as string;
    expect(await main(['del', id, '--owner', 'fixture'])).toBe(0);
    // Both write the job configuration only; the run state is the resident Relay's to write.
    expect(existsSync(join(dir, 'cron-jobs-state.json'))).toBe(false);

    expect(kill).not.toHaveBeenCalled();
    expect(warn.mock.calls.filter(call => call[0] === ADOPTION_NOTICE)).toHaveLength(2);
    expect(ADOPTION_NOTICE).toContain('pulse-relay reload');
  });

  it('add refuses a zone outside the schedule.tz contract and writes nothing', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'relay-jobs-cli-'));
    tempDirs.push(dir);
    const cronPath = join(dir, 'cron-jobs.json');
    vi.stubEnv('PULSE_RELAY_PATHS', undefined);
    vi.stubEnv('CRON_JOBS_PATH', cronPath);
    vi.stubEnv('CRON_JOBS_STATE_PATH', join(dir, 'cron-jobs-state.json'));
    vi.stubEnv('HOME', dir);
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    vi.spyOn(console, 'log').mockImplementation(() => undefined);
    const { main } = await import('../src/relay-jobs.js');

    for (const tz of ['PST', 'us/eastern', 'ASIA/KOLKATA', '+08:00']) {
      expect(await main(['add', '--cron', '0 9 * * *', '--prompt', 'fixture', '--tz', tz]), tz).toBe(1);
    }
    expect(error.mock.calls.map(call => String(call[0])).join('\n')).toContain('schedule.tz');
    expect(existsSync(cronPath)).toBe(false);
    expect(await main(['add', '--cron', '0 9 * * *', '--prompt', 'fixture', '--tz', 'Asia/Calcutta'])).toBe(0);
    expect(JSON.parse(readFileSync(cronPath, 'utf-8')).jobs[0].schedule).toEqual({ expr: '0 9 * * *', tz: 'Asia/Calcutta' });
  });
});

describe('relay-jobs add --wi', () => {
  it('books the job to a WI, takes none as no WI, and refuses a bad or missing value without writing', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'relay-jobs-cli-'));
    tempDirs.push(dir);
    const cronPath = join(dir, 'cron-jobs.json');
    vi.stubEnv('PULSE_RELAY_PATHS', undefined);
    vi.stubEnv('CRON_JOBS_PATH', cronPath);
    vi.stubEnv('CRON_JOBS_STATE_PATH', join(dir, 'cron-jobs-state.json'));
    vi.stubEnv('HOME', dir);
    const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    vi.spyOn(console, 'log').mockImplementation(() => undefined);
    const { main } = await import('../src/relay-jobs.js');
    const jobs = () => JSON.parse(readFileSync(cronPath, 'utf-8')).jobs as Array<Record<string, any>>;

    for (const argv of [['--wi'], ['--wi', 'wi_2026101_418'], ['--wi', 'WI_20261015_418'], ['--wi', '--owner', 'hestia']]) {
      expect(await main(['add', '--cron', '0 9 * * *', '--prompt', 'p', '--owner', 'hestia', ...argv]), argv.join(' ')).toBe(1);
    }
    expect(existsSync(cronPath)).toBe(false);
    expect(error.mock.calls.map(call => String(call[0])).join('\n')).toContain('--wi 缺少取值');
    expect(await main(['add', '--cron', '0 9 * * *', '--prompt', 'p', '--owner', 'hestia', '--wi', 'wi_20261015_418'])).toBe(0);
    expect(jobs().at(-1)!.wi).toBe('wi_20261015_418');
    vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 1);
    expect(await main(['add', '--cron', '0 3 * * *', '--prompt', 'p', '--owner', 'hestia', '--wi', 'none'])).toBe(0);
    expect(jobs()).toHaveLength(2);
    expect(jobs().at(-1)).not.toHaveProperty('wi');
    vi.spyOn(Date, 'now').mockReturnValue(Date.now() + 2);
    // Other flags keep their parsing: free text that looks like a flag is still a value.
    expect(await main(['add', '--cron', '0 4 * * *', '--prompt', '--format json', '--owner', 'hestia'])).toBe(0);
    expect(jobs().at(-1)!.agent.prompt).toBe('--format json');
  });
});

interface Captured { url?: string; headers?: IncomingHttpHeaders; body?: unknown }

/** A stand-in resident Relay answering /internal/jobs/run with a fixed reply. */
async function fakeRelay(status: number, reply: unknown): Promise<{ port: number; captured: Captured }> {
  const captured: Captured = {};
  const server = createServer((req, res) => {
    let raw = '';
    req.on('data', chunk => { raw += chunk; });
    req.on('end', () => {
      Object.assign(captured, { url: req.url, headers: req.headers, body: JSON.parse(raw) });
      res.writeHead(status, { 'content-type': 'application/json' });
      res.end(JSON.stringify(reply));
    });
  });
  servers.push(server);
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  return { port: (server.address() as AddressInfo).port, captured };
}

async function loadCli(env: Record<string, string | undefined>) {
  const dir = mkdtempSync(join(tmpdir(), 'relay-jobs-run-'));
  tempDirs.push(dir);
  const cronPath = join(dir, 'cron-jobs.json');
  writeFileSync(cronPath, JSON.stringify({ version: 2, jobs: [{
    id: 'daily', name: 'Daily', enabled: true, owner: 'system',
    schedule: { expr: '0 6 * * *', tz: 'Asia/Shanghai' },
    agent: { workspace: dir, prompt: 'fixture', timeout: 10 },
    delivery: { mode: 'none' },
  }] }));
  vi.stubEnv('PULSE_RELAY_PATHS', undefined);
  vi.stubEnv('CRON_JOBS_PATH', cronPath);
  vi.stubEnv('CRON_JOBS_STATE_PATH', join(dir, 'cron-jobs-state.json'));
  vi.stubEnv('PULSE_CODEX_MODELS_CACHE_PATH', join(dir, 'absent-models.json'));
  vi.stubEnv('HOME', dir);
  vi.stubEnv('RELAY_HTTP_HOST', undefined);
  vi.stubEnv('RELAY_STATUS_HOST', undefined);
  for (const [key, value] of Object.entries(env)) vi.stubEnv(key, value);
  const log = vi.spyOn(console, 'log').mockImplementation(() => undefined);
  const error = vi.spyOn(console, 'error').mockImplementation(() => undefined);
  vi.spyOn(console, 'warn').mockImplementation(() => undefined);
  const { main } = await import('../src/relay-jobs.js');
  const text = (spy: typeof log) => spy.mock.calls.map(call => String(call[0])).join('\n');
  return { main, out: () => text(log), err: () => text(error) };
}

describe('relay-jobs run', () => {
  it('asks the resident Relay to run the job with its token and returns once accepted', async () => {
    const relay = await fakeRelay(202, { ok: true, jobId: 'daily', name: 'Daily', acceptedAt: '2026-11-03T05:00:00.000Z' });
    const cli = await loadCli({ RELAY_HTTP_PORT: String(relay.port), RELAY_INTERNAL_TOKEN: 'secret' });

    expect(await cli.main(['run', 'daily'])).toBe(0);
    expect(relay.captured.url).toBe('/internal/jobs/run');
    expect(relay.captured.headers?.['x-relay-token']).toBe('secret');
    expect(relay.captured.body).toEqual({ jobId: 'daily' });
    expect(cli.out()).toContain('已交运行中的 Relay 执行');
    expect(cli.out()).toContain('pulse-relay jobs list');
  });

  it('reports a refused run without retrying it locally', async () => {
    const relay = await fakeRelay(409, { ok: false, error: 'job_running', jobId: 'daily' });
    const cli = await loadCli({ RELAY_HTTP_PORT: String(relay.port) });

    expect(await cli.main(['run', 'daily'])).toBe(1);
    expect(cli.err()).toContain('正在运行或排队');
    expect(cli.out()).not.toContain('本地运行');
  });

  it('fails with a --local hint when the resident Relay is unknown or unreachable', async () => {
    const unknown = await loadCli({ RELAY_HTTP_PORT: undefined });
    expect(await unknown.main(['run', 'daily'])).toBe(1);
    expect(unknown.err()).toContain('--local');

    vi.restoreAllMocks();
    vi.resetModules();
    // A port that was just listening and is now closed refuses the connection.
    const { port } = await fakeRelay(202, {});
    await new Promise(resolve => servers.pop()!.close(resolve));
    const unreachable = await loadCli({ RELAY_HTTP_PORT: String(port) });
    expect(await unreachable.main(['run', 'daily'])).toBe(1);
    expect(unreachable.err()).toContain('连不上运行中的 Relay');
    expect(unreachable.err()).toContain('--local');
  });

  it('--local runs in this process, says it does not deliver, makes no Relay request and writes no run state', async () => {
    const relay = await fakeRelay(202, {});
    const cli = await loadCli({ RELAY_HTTP_PORT: String(relay.port) });

    // The resident Relay's state, with a claim this process never saw being made.
    const statePath = process.env['CRON_JOBS_STATE_PATH']!;
    const resident = JSON.stringify({ version: 1, jobs: { daily: { consecutiveErrors: 0,
      quotaRetries: [{ scheduledFor: '2026-11-03T22:00:00.000Z', attempts: 1, startedAttempt: 1 }] } } });
    writeFileSync(statePath, resident);

    // The absent model catalog fails the run before any runtime is spawned.
    expect(await cli.main(['run', 'daily', '--local'])).toBe(1);
    expect(cli.out()).toContain('本地运行，不投递');
    expect(relay.captured.url).toBeUndefined();
    // Past the run-state debounce: the trial wrote no result over the resident's state.
    await new Promise(resolve => setTimeout(resolve, 400));
    expect(readFileSync(statePath, 'utf-8')).toBe(resident);
  });

  it('--local resolves the owner principal ccPrompt as the resident Relay does, and keeps the default without a readable config', async () => {
    const actual = await vi.importActual<typeof import('../src/scheduler.js')>('../src/scheduler.js');
    const createScheduler = vi.fn(actual.createScheduler);
    vi.doMock('../src/scheduler.js', () => ({ ...actual, createScheduler }));
    const configDir = mkdtempSync(join(tmpdir(), 'relay-jobs-ccprompt-'));
    tempDirs.push(configDir);
    const configPath = join(configDir, 'relay.json');
    writeFileSync(configPath, JSON.stringify({ users: [{ userId: 'owner', chatId: '1', defaultAgent: 'hypnos', agents: [
      { id: 'hypnos', name: 'Hypnos', emoji: 'H', workspace: configDir, ccPrompt: { gitStatus: false } },
      { id: 'hypnos-tg', harnessAgentId: 'hypnos', name: 'Hypnos', emoji: 'H', workspace: configDir, ccPrompt: { gitStatus: false } },
      { id: 'aki', name: 'Aki', emoji: 'A', workspace: configDir },
    ] }] }));
    const configured = await loadCli({ RELAY_HTTP_PORT: undefined, RELAY_CONFIG_PATH: configPath });
    await configured.main(['run', 'daily', '--local']);
    const ccPromptFor = createScheduler.mock.calls[0]![2]!.ccPromptFor!;
    expect(ccPromptFor('hypnos')).toEqual({ gitStatus: false });
    expect(ccPromptFor('aki')).toBeUndefined();

    // An unrelated Agent, and the owner's own Agent, with an invalid principal neither
    // stop the config from loading nor make the resolver throw.
    createScheduler.mockClear();
    vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    const invalidPath = join(configDir, 'relay-invalid.json');
    writeFileSync(invalidPath, JSON.stringify({ users: [{ userId: 'owner', chatId: '1', defaultAgent: 'hypnos', agents: [
      { id: 'hypnos', name: 'Hypnos', emoji: 'H', workspace: configDir, ccPrompt: { gitStatus: false } },
      { id: 'other', harnessAgentId: 'other.agent', name: 'Other', emoji: 'O', workspace: configDir, ccPrompt: { gitStatus: true } },
      { id: 'broken', harnessAgentId: 'bad.id', name: 'Broken', emoji: 'B', workspace: configDir, ccPrompt: { gitStatus: false } },
    ] }] }));
    const invalid = await loadCli({ RELAY_HTTP_PORT: undefined, RELAY_CONFIG_PATH: invalidPath });
    await invalid.main(['run', 'daily', '--local']);
    const invalidFor = createScheduler.mock.calls[0]![2]!.ccPromptFor!;
    expect(invalidFor('hypnos')).toEqual({ gitStatus: false });
    expect(() => invalidFor('broken')).not.toThrow();
    expect(invalidFor('broken')).toBeUndefined();

    createScheduler.mockClear();
    const unreadable = await loadCli({ RELAY_HTTP_PORT: undefined, RELAY_CONFIG_PATH: join(configDir, 'missing.json') });
    await unreadable.main(['run', 'daily', '--local']);
    expect(createScheduler.mock.calls[0]![2]!.ccPromptFor!('hypnos')).toBeUndefined();
    vi.doUnmock('../src/scheduler.js');
  });
});
