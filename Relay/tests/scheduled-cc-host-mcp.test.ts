import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { CC_COMPACT_TOOL, CC_SESSION_WI_SERVER, CC_SESSION_WI_TOOL, type CcSessionWiMcp } from '../src/cc-session-wi-mcp.js';
import { createCcBatchRuntimeAdapter, createCcInteractiveBatchRuntimeAdapter } from '../src/runtime.js';
import { ccPiState, ccPiWrites } from '../src/cc-write-boundary.js';
import { CC_CHILD_SETTINGS, CC_DISALLOWED_TOOLS, CC_GIT_RULES, ccAgentWorktreeGuardSettings, type CcPromptOptions } from '../src/cc-session-settings.js';
import { createPool } from '../src/pool.js';
import { issueAgentJobsKey } from '../src/agent-jobs-auth.js';

const fixture = vi.hoisted(() => ({
  data: undefined as string | undefined,
  core: { extension: '/core/runtime/pi.mjs', python: '/core/python', entrypoint: '/core/harness.pyz' } as
    { extension: string; python: string; entrypoint: string } | undefined,
}));
const { spawnMock } = vi.hoisted(() => ({ spawnMock: vi.fn() }));

vi.mock('../src/managed-paths.js', async (original) => ({
  ...await original<typeof import('../src/managed-paths.js')>(),
  managedRelayPath: (key: string, selected?: string) => (key === 'dataDir' ? fixture.data : selected),
}));
vi.mock('../src/native-work-item-command.js', async (original) => ({
  ...await original<typeof import('../src/native-work-item-command.js')>(),
  nodeWorkItemCore: () => fixture.core,
  readSessionAccess: () => [],
}));
// The scheduled session proof and its capture are covered elsewhere.
vi.mock('../src/native-core-runtime.js', async (original) => ({
  ...await original<typeof import('../src/native-core-runtime.js')>(),
  observeScheduledSession: () => undefined,
  observeNativeSession: () => undefined,
}));
vi.mock('../src/collaboration-capture.js', () => ({ captureScheduledSession: () => undefined }));
vi.mock('node:child_process', async (original) => ({
  ...await original<typeof import('node:child_process')>(),
  spawn: spawnMock,
}));
vi.mock('../src/owned-process.js', async () => ({
  spawnOwnedProcess: (await import('node:child_process')).spawn,
}));

const sessionWiMcp: CcSessionWiMcp = {
  server: { type: 'stdio', command: '/reviewed/python', args: ['/release/ComputeCost/runtime/codex-mcp-request-purpose.py', '--host', 'cc'] },
};

/** A child that exits once its input ends (print batch) or at once (interactive bridge). */
function child(exitAtOnce: boolean) {
  const value = Object.assign(new EventEmitter(), {
    stdin: new PassThrough(), stdout: new PassThrough(), stderr: new PassThrough(),
    pid: 1234567, killed: false,
    kill: vi.fn((signal?: string) => { value.killed = true; value.emit('exit', 0, signal); return true; }),
  });
  const exit = () => setImmediate(() => { value.stdout.end(); value.emit('exit', 0, null); value.emit('close', 0, null); });
  if (exitAtOnce) exit(); else value.stdin.on('finish', exit);
  return value;
}

function mcpConfig(args: string[]): { mcpServers: Record<string, any> } {
  expect(args.filter((arg) => arg === '--mcp-config')).toHaveLength(1);
  return JSON.parse(args[args.indexOf('--mcp-config') + 1]);
}

describe('scheduled CC runs get the conversation Host MCP servers', () => {
  let home: string;
  beforeEach(() => {
    home = realpathSync(mkdtempSync(join(tmpdir(), 'scheduled-cc-mcp-')));
    vi.stubEnv('HOME', home);
    vi.stubEnv('CLAUDE_BIN', '/fixture/claude');
    vi.stubEnv('RELAY_CC_OAUTH_ENV_FILE', undefined as unknown as string);
    fixture.data = join(home, 'data');
    fixture.core = { extension: '/core/runtime/pi.mjs', python: '/core/python', entrypoint: '/core/harness.pyz' };
    spawnMock.mockReset();
  });
  afterEach(() => {
    vi.unstubAllEnvs();
    rmSync(home, { recursive: true, force: true });
  });

  async function batchArgs(input: { ccWriteBoundary?: boolean; ccRepoAccess?: { allowedDomains?: string[] }; ccPrompt?: CcPromptOptions } = {}, mcp: CcSessionWiMcp | null = sessionWiMcp) {
    spawnMock.mockImplementation(() => child(false));
    await createCcBatchRuntimeAdapter({ sessionWiMcp: mcp ?? undefined }).run({ workspace: home, prompt: 'review', timeoutMs: 5000, ...input });
    return spawnMock.mock.calls.at(-1)![1] as string[];
  }

  it('the CC batch registers declare_session_wi and pulse_work_item, the core bridge carrying its own environment', async () => {
    const config = mcpConfig(await batchArgs());
    expect(Object.keys(config.mcpServers).sort()).toEqual([CC_SESSION_WI_SERVER, 'pulse'].sort());
    expect(config.mcpServers[CC_SESSION_WI_SERVER]).toEqual(sessionWiMcp.server);
    const core = config.mcpServers['pulse'];
    expect(core.args[0].endsWith(join('runtime', 'cc-work-item-core.mjs'))).toBe(true);
    // A scheduled run claims no tenant: the core reads the run from its scheduler proof.
    expect(core.env).toEqual({
      PULSE_WORK_ITEM_CORE_HOST: JSON.stringify(fixture.core),
      PULSE_CORE_REQUEST_STATE_ROOT: join(fixture.data!, 'native-requests'),
    });
  });

  it('neither CC batch offers request_compact, though the server could', async () => {
    const compactMcp: CcSessionWiMcp = { ...sessionWiMcp, compactServer: { ...sessionWiMcp.server,
      args: [...sessionWiMcp.server.args, '--request-compact'] } };
    const printArgs = await batchArgs({}, compactMcp);
    spawnMock.mockImplementation(() => child(true));
    await createCcInteractiveBatchRuntimeAdapter({ sessionWiMcp: compactMcp }).run({ workspace: home, prompt: 'review', timeoutMs: 1000 });
    const interactiveArgs = spawnMock.mock.calls.at(-1)![1] as string[];
    for (const args of [printArgs, interactiveArgs]) {
      expect(mcpConfig(args).mcpServers[CC_SESSION_WI_SERVER]).toEqual(sessionWiMcp.server);
      expect(args.join(' ')).not.toContain(CC_COMPACT_TOOL);
    }
  });

  it('the interactive batch passes the same servers past --bare', async () => {
    spawnMock.mockImplementation(() => child(true));
    await createCcInteractiveBatchRuntimeAdapter({ sessionWiMcp }).run({ workspace: home, prompt: 'review', timeoutMs: 1000 });
    const args = spawnMock.mock.calls.at(-1)![1] as string[];
    expect(args).toContain('--bare');
    expect(mcpConfig(args)).toEqual(mcpConfig(await batchArgs()));
  });

  it('matches the conversation servers apart from the core environment the conversation process carries', async () => {
    spawnMock.mockImplementation(() => child(false));
    const pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print', sessionWiMcp });
    try {
      const pending = pool.spawn({ tenantId: 'fixture', sessionId: 'cc-session', workspace: home, ccMode: 'print' });
      spawnMock.mock.results.at(-1)!.value.stdout.write('{"type":"system","subtype":"init","content":"ready"}\n');
      await pending;
      const chatArgs = spawnMock.mock.calls.at(-1)![1] as string[];
      const chat = mcpConfig(chatArgs);
      expect(chatArgs[chatArgs.indexOf('--allowed-tools') + 1].split(',')).toEqual(expect.arrayContaining(
        ['mcp__pulse__pulse_work_item', 'mcp__pulse__pulse_stats', CC_SESSION_WI_TOOL]));
      const scheduled = mcpConfig(await batchArgs());
      const { env, ...scheduledCore } = scheduled.mcpServers['pulse'];
      expect(env).toBeDefined();
      expect({ ...scheduled.mcpServers, pulse: scheduledCore }).toEqual(chat.mcpServers);
    } finally {
      await pool.killAll();
      pool.dispose();
    }
  });

  it('gives a pool conversation its jobs key and pulse_jobs, and a scheduled run neither', async () => {
    spawnMock.mockImplementation(() => child(false));
    const pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print', sessionWiMcp });
    try {
      const pending = pool.spawn({ tenantId: 'fixture', sessionId: 'cc-session', workspace: home, ccMode: 'print' });
      spawnMock.mock.results.at(-1)!.value.stdout.write('{"type":"system","subtype":"init","content":"ready"}\n');
      await pending;
      const [, chatArgs, chatOptions] = spawnMock.mock.calls.at(-1)! as [string, string[], { env: Record<string, string> }];
      expect(chatArgs[chatArgs.indexOf('--allowed-tools') + 1].split(',')).toContain('mcp__pulse__pulse_jobs');
      expect(chatOptions.env['PULSE_AGENT_JOBS_KEY_FILE']).toBe(issueAgentJobsKey(fixture.data!, 'fixture'));
      const scheduled = await batchArgs();
      expect(scheduled.join(' ')).not.toContain('mcp__pulse__pulse_jobs');
      expect(JSON.stringify(mcpConfig(scheduled))).not.toContain('PULSE_AGENT_JOBS_KEY_FILE');
    } finally {
      await pool.killAll();
      pool.dispose();
    }
  });

  it('turns CC auto memory off in both CC batches, whatever the caller environment says', async () => {
    spawnMock.mockImplementation(() => child(false));
    await createCcBatchRuntimeAdapter({ sessionWiMcp }).run({ workspace: home, prompt: 'review', timeoutMs: 5000,
      env: { CLAUDE_CODE_DISABLE_AUTO_MEMORY: '0' } });
    expect(spawnMock.mock.calls.at(-1)![2].env.CLAUDE_CODE_DISABLE_AUTO_MEMORY).toBe('1');
    spawnMock.mockImplementation(() => child(true));
    await createCcInteractiveBatchRuntimeAdapter({ sessionWiMcp }).run({ workspace: home, prompt: 'review', timeoutMs: 1000 });
    expect(spawnMock.mock.calls.at(-1)![2].env.CLAUDE_CODE_DISABLE_AUTO_MEMORY).toBe('1');
  });

  it('caps the auto-compact window at 400k in both CC batches, whatever the caller environment says', async () => {
    const cap = { CLAUDE_CODE_AUTO_COMPACT_WINDOW: '400000' };
    spawnMock.mockImplementation(() => child(false));
    await createCcBatchRuntimeAdapter({ sessionWiMcp }).run({ workspace: home, prompt: 'review', timeoutMs: 5000,
      ccModel: 'claude-sonnet-5-20260801', env: { CLAUDE_CODE_AUTO_COMPACT_WINDOW: '1000000' } });
    spawnMock.mockImplementation(() => child(true));
    await createCcInteractiveBatchRuntimeAdapter({ sessionWiMcp }).run({ workspace: home, prompt: 'review', timeoutMs: 1000,
      ccModel: 'opus', env: { CLAUDE_CODE_AUTO_COMPACT_WINDOW: '1000000' } });
    for (const [, args, options] of spawnMock.mock.calls.slice(-2) as Array<[string, string[], { env: NodeJS.ProcessEnv }]>) {
      expect(options.env).toMatchObject(cap);
      expect(JSON.parse(args[args.lastIndexOf('--settings') + 1]).env).toMatchObject(cap);
    }
  });

  it('removes the tools a Relay Agent cannot use from both CC batches', async () => {
    for (const args of [await batchArgs(), await interactiveArgs()]) {
      const at = args.indexOf('--disallowed-tools');
      expect(args.slice(at + 1, at + 1 + CC_DISALLOWED_TOOLS.length)).toEqual([...CC_DISALLOWED_TOOLS]);
      expect(args[at + 1 + CC_DISALLOWED_TOOLS.length].startsWith('--')).toBe(true);
    }
  });

  it('refuses Agent worktree isolation through the batch --settings hook', async () => {
    const args = await batchArgs();
    const settings = JSON.parse(args[args.indexOf('--settings') + 1]);
    expect(settings.hooks.PreToolUse.map((group: { matcher: string }) => group.matcher)).toContain('Agent');
  });

  it('keeps the write boundary in the single --settings value beside the servers', async () => {
    const args = await batchArgs({ ccWriteBoundary: true });
    expect(args.filter((arg) => arg === '--settings')).toHaveLength(1);
    const settings = JSON.parse(args[args.indexOf('--settings') + 1]);
    const pi = ccPiState(home, home, join(fixture.data, 'cc-pi-agent'), basename(settings.env.PI_CODING_AGENT_DIR));
    expect(settings.sandbox).toMatchObject({ enabled: true, filesystem: { allowWrite: [home, ...ccPiWrites(pi)] } });
    expect(Object.keys(mcpConfig(args).mcpServers)).toContain(CC_SESSION_WI_SERVER);
    expect(settings.sandbox.network).toBeUndefined();
    const access = await batchArgs({ ccWriteBoundary: true, ccRepoAccess: { allowedDomains: ['github.com'] } });
    expect(JSON.parse(access[access.indexOf('--settings') + 1]).sandbox.network).toEqual({ allowedDomains: ['github.com'] });
  });

  async function interactiveArgs(ccPrompt?: CcPromptOptions) {
    spawnMock.mockImplementation(() => child(true));
    await createCcInteractiveBatchRuntimeAdapter({ sessionWiMcp }).run({ workspace: home, prompt: 'review', timeoutMs: 1000, ccPrompt });
    return spawnMock.mock.calls.at(-1)![1] as string[];
  }

  function subscription() {
    const file = join(home, 'cc-oauth.env');
    writeFileSync(file, 'CLAUDE_CODE_OAUTH_TOKEN=fixture-subscription-token\n', { mode: 0o600 });
    vi.stubEnv('RELAY_CC_OAUTH_ENV_FILE', file);
  }

  /** The argv apart from the session id each run draws afresh. */
  function stable(args: string[]) {
    return args.map((arg, index) => args[index - 1] === '--session-id' ? '<session>' : arg);
  }

  it("applies the owner's gitStatus: false to both CC batches in the single --settings value", async () => {
    subscription();
    const bounded = await batchArgs({ ccWriteBoundary: true, ccPrompt: { gitStatus: false } });
    expect(bounded.filter((arg) => arg === '--settings')).toHaveLength(1);
    const settings = JSON.parse(bounded[bounded.indexOf('--settings') + 1]);
    expect(settings).toMatchObject({ includeGitInstructions: false, apiKeyHelper: '',
      env: { ANTHROPIC_BASE_URL: 'https://api.anthropic.com' }, sandbox: { enabled: true } });
    expect(settings.hooks.PreToolUse.map((group: { matcher: string }) => group.matcher))
      .toEqual(['Agent', 'Edit|Write|MultiEdit|NotebookEdit']);
    expect(bounded.filter((arg) => arg === '--append-system-prompt')).toHaveLength(1);
    expect(bounded[bounded.indexOf('--append-system-prompt') + 1]).toBe(CC_GIT_RULES);
    // A batch run is a new session each time: nothing is recorded for a resume.
    expect(bounded).not.toContain('--resume');

    const interactive = await interactiveArgs({ gitStatus: false });
    expect(interactive).toContain('--bare');
    expect(interactive.filter((arg) => arg === '--settings')).toHaveLength(1);
    expect(JSON.parse(interactive[interactive.indexOf('--settings') + 1])).toMatchObject({
      includeGitInstructions: false, apiKeyHelper: '', env: { ANTHROPIC_BASE_URL: 'https://api.anthropic.com' } });
    expect(interactive[interactive.indexOf('--append-system-prompt') + 1]).toBe(CC_GIT_RULES);
  });

  it('keeps both CC batch argvs as they were without gitStatus: false', async () => {
    subscription();
    const batch = stable(await batchArgs());
    const interactive = stable(await interactiveArgs());
    for (const ccPrompt of [{}, { gitStatus: true }, { systemPrompt: 'replace' as const }]) {
      expect(stable(await batchArgs({ ccPrompt }))).toEqual(batch);
      expect(stable(await interactiveArgs(ccPrompt))).toEqual(interactive);
    }
    expect(batch).not.toContain('--append-system-prompt');
    expect(JSON.parse(batch[batch.indexOf('--settings') + 1])).not.toHaveProperty('includeGitInstructions');
    // Without the subscription credential the child settings, the worktree guard and the flag make the single --settings value.
    vi.stubEnv('RELAY_CC_OAUTH_ENV_FILE', undefined as unknown as string);
    const plain = await batchArgs();
    expect(JSON.parse(plain[plain.indexOf('--settings') + 1])).toEqual({ ...CC_CHILD_SETTINGS, ...ccAgentWorktreeGuardSettings() });
    const alone = await batchArgs({ ccPrompt: { gitStatus: false } });
    expect(JSON.parse(alone[alone.indexOf('--settings') + 1]))
      .toEqual({ includeGitInstructions: false, ...CC_CHILD_SETTINGS, ...ccAgentWorktreeGuardSettings() });
  });

  it('registers only what resolved', async () => {
    fixture.data = undefined;
    expect(Object.keys(mcpConfig(await batchArgs()).mcpServers)).toEqual([CC_SESSION_WI_SERVER]);
    fixture.data = join(home, 'data');
    expect(Object.keys(mcpConfig(await batchArgs({}, null)).mcpServers)).toEqual(['pulse']);
    fixture.core = undefined;
    expect(await batchArgs({}, null)).not.toContain('--mcp-config');
  });
});
