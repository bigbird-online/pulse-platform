/**
 * Human-approved session access: Relay reads the kernel's grants before a human
 * turn and resumes the same CC session with exactly those paths opened.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { createPool } from '../src/pool.js';
import { WRITE_BOUNDARY_MATCHER, ccPiEnv, ccPiState, ccPiWrites, ccSandboxEnv } from '../src/cc-write-boundary.js';
import { createConversationRuntimeManager, createPoolConversationAdapter } from '../src/conversation-runtime.js';
import { createMaintenanceBarrier } from '../src/maintenance-barrier.js';
import { persistQueuedTurns } from '../src/shutdown-interrupts.js';
import type { PersistedSession, StreamJsonMessage } from '../src/types.js';
import { resetStandingAccessCache, standingAccessFor } from '../src/standing-access.js';
import { CC_COMPACT_TOOL, type CcSessionWiMcp } from '../src/cc-session-wi-mcp.js';
import { COMPACT_CONTINUE_PROMPT } from '../src/cc-compact.js';

/** The file-write boundary hook among the PreToolUse groups of one --settings value. */
function boundaryHook(settings: { hooks: { PreToolUse: Array<{ matcher: string; hooks: Array<{ args: string[] }> }> } }) {
  return settings.hooks.PreToolUse.find((group) => group.matcher === WRITE_BOUNDARY_MATCHER)!.hooks[0];
}

/** The sandbox write list without Pi's writes (ccPiWrites): the session roots the hook judges. */
function sessionRoots(allowWrite: string[]): string[] {
  return allowWrite.filter((path) => !path.includes(join('.pi', 'agent')) && !path.includes('cc-pi-agent'));
}

const access = vi.fn();
const standing = vi.fn(async () => new Map());
const fixture = vi.hoisted(() => {
  const { mkdtempSync: make } = require('node:fs') as typeof import('node:fs');
  const { tmpdir: temp } = require('node:os') as typeof import('node:os');
  return { data: make(require('node:path').join(temp(), 'session-access-data-')) as string };
});
vi.mock('../src/managed-paths.js', async (original) => ({
  ...(await original<typeof import('../src/managed-paths.js')>()),
  managedRelayPath: (key: string, selected?: string) => (key === 'dataDir' ? fixture.data : selected),
}));
vi.mock('../src/native-work-item-command.js', async (original) => ({
  ...(await original<typeof import('../src/native-work-item-command.js')>()),
  nodeWorkItemCore: () => ({ extension: '/fixture/ext.mjs', python: '/fixture/python', entrypoint: '/fixture/harness.pyz' }),
  // An array is the merged view whose standing rows are the readback; an object is the readback.
  readSessionAccess: async (...args: unknown[]) => { const value = await access(...args);
    return Array.isArray(value)
      ? { access: value, standing: value.filter((row: { standing?: true }) => row.standing), workspaces: [] } : value; },
  readStandingAccess: () => standing(),
}));
vi.mock('../src/native-core-runtime.js', async (original) => ({
  ...(await original<typeof import('../src/native-core-runtime.js')>()),
  observeNativeSession: () => {},
}));
let mockSpawn: ReturnType<typeof vi.fn>;
vi.mock('node:child_process', async (original) => ({
  ...(await original<typeof import('node:child_process')>()),
  spawn: (...args: unknown[]) => mockSpawn(...args),
}));
vi.mock('../src/owned-process.js', async () => ({
  spawnOwnedProcess: (await import('node:child_process')).spawn,
}));

function child(pid: number) {
  const proc = Object.assign(new EventEmitter(), {
    stdin: new PassThrough(), stdout: new PassThrough(), stderr: new PassThrough(), pid, killed: false,
  }) as EventEmitter & { stdin: PassThrough; stdout: PassThrough; stderr: PassThrough;
    pid: number; killed: boolean; kill: ReturnType<typeof vi.fn> };
  proc.kill = vi.fn(() => { proc.killed = true; proc.emit('exit', 0, 'SIGTERM'); return true; });
  return proc;
}

describe('pool — human-approved session access', () => {
  let pool: ReturnType<typeof createPool>;
  const dir = mkdtempSync(join(tmpdir(), 'session-access-'));
  afterEach(() => { pool?.dispose(); access.mockReset(); resetStandingAccessCache(); vi.restoreAllMocks(); });

  it('resumes the same session only when the approved paths change', async () => {
    mockSpawn = vi.fn().mockReturnValueOnce(child(9201)).mockReturnValueOnce(child(9202));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'owner:hestia', workspace: dir, sessionId: 'hestia-access', ccModel: 'opus' });
    access.mockResolvedValueOnce([]);
    await pool.send('owner:hestia', { type: 'human', content: 'first' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(1);

    const granted = [{ path: dir, mode: 'write' as const }];
    access.mockResolvedValue(granted);
    pool.get('owner:hestia')!.state = 'ready';
    await pool.send('owner:hestia', { type: 'human', content: 'after approval' }).catch(() => {});
    expect(access).toHaveBeenLastCalledWith(9201);
    expect(mockSpawn).toHaveBeenCalledTimes(2);
    const args = mockSpawn.mock.calls[1][1] as string[];
    expect(args.slice(args.indexOf('--add-dir'), args.indexOf('--add-dir') + 2)).toEqual(['--add-dir', dir]);
    expect(args[args.indexOf('--append-system-prompt') + 1]).toContain(`会话授权：${dir}/（可读写`);
    expect(pool.get('owner:hestia')!.process.pid).toBe(9202);

    pool.get('owner:hestia')!.state = 'ready';
    await pool.send('owner:hestia', { type: 'human', content: 'same access' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(2);

    access.mockRejectedValue(new Error('session_access_unavailable'));
    pool.get('owner:hestia')!.state = 'ready';
    await pool.send('owner:hestia', { type: 'human', content: 'readback down' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(2);
    rmSync(dir, { recursive: true, force: true });
  });

  for(const durable of [false,true])it(`writes an acknowledged prompt exactly once after a same-session access refresh (durable callback ${durable})`,async()=>{
    const workspace=mkdtempSync(join(tmpdir(),'access-refresh-delivery-')),before=child(9251),after=child(9252),onShutdownQueued=vi.fn();
    const input:string[]=[];before.stdin.on('data',chunk=>input.push(`old:${chunk}`));after.stdin.on('data',chunk=>input.push(`new:${chunk}`));
    mockSpawn=vi.fn().mockReturnValueOnce(before).mockReturnValueOnce(after);
    pool=createPool({cleanupIntervalMs:999999,ccMode:'print',...(durable?{onShutdownQueued}:{})});
    const runtime=createConversationRuntimeManager();runtime.register(createPoolConversationAdapter(pool));
    try{
      await runtime.spawn({tenantId:'owner:refresh',runtime:'cc',workspace,sessionId:'same-session',ccModel:'opus'});
      access.mockResolvedValue([{path:workspace,mode:'write'}]);
      let accepted=0;await runtime.send('owner:refresh',{type:'human',content:'deliver after grant refresh'},{seq:50,onAccepted:()=>{accepted++;}});
      expect(accepted).toBeGreaterThan(0);expect(mockSpawn).toHaveBeenCalledTimes(2);
      expect(runtime.get('owner:refresh')?.sessionId).toBe('same-session');expect(runtime.get('owner:refresh')?.process?.pid).toBe(9252);
      expect(input.filter(text=>text.includes('deliver after grant refresh'))).toHaveLength(1);
      expect(input.find(text=>text.includes('deliver after grant refresh'))).toMatch(/^new:/);
      expect(onShutdownQueued).not.toHaveBeenCalled();
    }finally{runtime.dispose();rmSync(workspace,{recursive:true,force:true});}
  });

  it('lists the shared repositories and SSOT read-only for every session without opening them for writing', async () => {
    const root = realpathSync(mkdtempSync(join(tmpdir(), 'coevo-')));
    const workspace = join(root, 'PARA', 'aki-space');
    const repos = [root, join(root, 'Bigbird', 'PULSE'), join(root, 'Bigbird', 'Oikos')];
    mkdirSync(join(root, 'ssot'));
    for (const repo of repos.slice(1)) mkdirSync(repo, { recursive: true });
    mkdirSync(workspace, { recursive: true });
    const sclHost = join(root, 'Bigbird', 'PULSE', 'data', 'agent-harness', 'scl-host');
    mkdirSync(sclHost, { recursive: true });
    mockSpawn = vi.fn().mockReturnValueOnce(child(9301));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'owner:aki', workspace, sessionId: 'aki-ssot', ccModel: 'opus', ccWriteBoundary: true });
    const args = mockSpawn.mock.calls[0][1] as string[];
    const prompt = args[args.indexOf('--append-system-prompt') + 1];
    const ssot = join(root, 'ssot');
    expect(prompt).toContain(`- 共享仓库（只读）：${repos.map((repo) => `${repo}/`).join('、')}（本机共享检出；`);
    expect(prompt).toContain('不得在其中建 worktree');
    expect(prompt).toContain('- 共享仓库内不得读取（本会话工作区与授权路径不在此限）：凭据与令牌文件（');
    expect(prompt).toContain(`${sclHost}/`);
    expect(prompt).not.toContain(`、${workspace}/`);
    expect(prompt).toContain(`- 规则正本：${ssot}/（共享 SSOT，修改走自己分支的 PR）\n禁止读取或写入上述目录以外`);
    const addDirs = args.filter((arg, index) => args[index - 1] === '--add-dir');
    const settings = JSON.parse(args[args.lastIndexOf('--settings') + 1]);
    const roots = sessionRoots(settings.sandbox.filesystem.allowWrite as string[]);
    expect(boundaryHook(settings).args[1]).toBe(JSON.stringify(roots));
    for (const path of [...repos, ssot]) {
      expect(addDirs).not.toContain(path);
      expect(roots).not.toContain(path);
    }
    expect(roots[0]).toBe(workspace);
    rmSync(root, { recursive: true, force: true });
  });

  it('lists only the shared repositories present on the node', async () => {
    const root = realpathSync(mkdtempSync(join(tmpdir(), 'coevo-')));
    const workspace = join(root, 'PARA', 'aki-space');
    mkdirSync(join(root, 'ssot'));
    mkdirSync(join(root, 'Bigbird', 'PULSE'), { recursive: true });
    mkdirSync(workspace, { recursive: true });
    mockSpawn = vi.fn().mockReturnValueOnce(child(9302));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'owner:aki', workspace, sessionId: 'aki-no-oikos', ccModel: 'opus' });
    const args = mockSpawn.mock.calls[0][1] as string[];
    const prompt = args[args.indexOf('--append-system-prompt') + 1];
    expect(prompt).toContain(`- 共享仓库（只读）：${root}/、${join(root, 'Bigbird', 'PULSE')}/（`);
    expect(prompt).not.toContain('Oikos');
    rmSync(root, { recursive: true, force: true });
  });

  it('opens the Agent standing read grants at spawn and keeps them when the readback agrees', async () => {
    const counterpart = mkdtempSync(join(tmpdir(), 'vigil-space-'));
    const row = { path: counterpart, mode: 'read' as const, standing: true as const };
    standing.mockResolvedValue(new Map([['vigil-33', [row]]]));
    mockSpawn = vi.fn().mockReturnValueOnce(child(9401));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'xb:vigil-33', workspace: dir, sessionId: 'vigil-33-standing', ccModel: 'opus',
      harnessAgentId: 'vigil-33' });
    const args = mockSpawn.mock.calls[0][1] as string[];
    expect(args[args.indexOf('--append-system-prompt') + 1]).toContain(`常驻授权：${counterpart}/（只读`);
    expect(args.filter((arg, index) => args[index - 1] === '--add-dir')).toContain(counterpart);
    access.mockResolvedValue([row]);
    await pool.send('xb:vigil-33', { type: 'human', content: 'read my base' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(1);
    rmSync(counterpart, { recursive: true, force: true });
  });

  it('keeps the standing grant when a session grant opens the same path', async () => {
    const counterpart = mkdtempSync(join(tmpdir(), 'vigil-space-'));
    const row = { path: counterpart, mode: 'read' as const, standing: true as const };
    standing.mockResolvedValue(new Map([['vigil-33', [row]]]));
    mockSpawn = vi.fn().mockReturnValueOnce(child(9411)).mockReturnValueOnce(child(9412));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'xb:vigil-33', workspace: dir, sessionId: 'vigil-33-overlap', ccModel: 'opus',
      harnessAgentId: 'vigil-33' });
    // The merged view shows one write row; the independent standing readback still holds the grant.
    access.mockResolvedValue({ access: [{ path: counterpart, mode: 'write' }], standing: [row], workspaces: [] });
    await pool.send('xb:vigil-33', { type: 'human', content: 'write there too' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(2);
    expect(await standingAccessFor('vigil-33')).toEqual([row]);
    rmSync(counterpart, { recursive: true, force: true });
  });

  it('enforces the write boundary for an Agent with ccWriteBoundary and keeps read grants read-only', async () => {
    const readable = mkdtempSync(join(tmpdir(), 'boundary-read-'));
    const writable = mkdtempSync(join(tmpdir(), 'boundary-write-'));
    const workspace = mkdtempSync(join(tmpdir(), 'vigil-xb-space-'));
    const cc = child(9501);
    mockSpawn = vi.fn().mockReturnValueOnce(cc);
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'xb:vigil-xb', workspace, sessionId: 'vigil-xb-boundary', ccModel: 'opus',
      ccWriteBoundary: true,
      sessionAccess: [{ path: readable, mode: 'read' }, { path: writable, mode: 'write' }] });
    const args = mockSpawn.mock.calls[0][1] as string[];
    const settings = JSON.parse(args[args.lastIndexOf('--settings') + 1]);
    const roots = sessionRoots(settings.sandbox.filesystem.allowWrite as string[]);
    expect(settings.sandbox).toMatchObject({ enabled: true, allowUnsandboxedCommands: false, failIfUnavailable: true });
    expect(settings.env).toMatchObject(ccSandboxEnv());
    expect(roots[0]).toBe(realpathSync(workspace));
    expect(roots[1]).toContain(join('.relay', 'outbox'));
    expect(roots.slice(2)).toEqual([realpathSync(writable)]);
    // Bash alone also gets Pi's agent directory in Relay's state and this workspace's Pi session directory.
    const pi = ccPiState(process.env['HOME'], workspace, join(fixture.data, 'cc-pi-agent'), basename(settings.env.PI_CODING_AGENT_DIR))!;
    expect(settings.sandbox.filesystem.allowWrite).toEqual([...roots, ...ccPiWrites(pi)]);
    expect(settings.env).toMatchObject(ccPiEnv(pi));
    // The directory is this session's: its CC process owns it, and its exit removes it.
    expect(readFileSync(`${pi.agentDir}.owner`, 'utf8')).toBe('9501\n');
    cc.emit('exit', 0, null);
    expect(existsSync(pi.agentDir)).toBe(false);
    expect(existsSync(`${pi.agentDir}.owner`)).toBe(false);
    expect(boundaryHook(settings)).toMatchObject({ args: [expect.any(String), JSON.stringify(roots), '[]'], onFailure: 'block' });
    expect(settings.sandbox.filesystem.denyWrite).toContain(join(realpathSync(workspace), '.claude'));
    expect(args.filter((arg, index) => args[index - 1] === '--add-dir')).toEqual([writable]);
    expect(args[args.indexOf('--append-system-prompt') + 1]).toContain('写入边界由系统强制');
    rmSync(readable, { recursive: true, force: true });
    rmSync(writable, { recursive: true, force: true });
    rmSync(workspace, { recursive: true, force: true });
  });

  it('opens the Agent commit repository Git data and domains to Bash and names them in the prompt', async () => {
    const workspace = realpathSync(mkdtempSync(join(tmpdir(), 'vigil-space-')));
    const repo = realpathSync(mkdtempSync(join(tmpdir(), 'commit-repo-')));
    mkdirSync(join(repo, '.git', 'objects'), { recursive: true });
    writeFileSync(join(repo, '.git', 'HEAD'), 'ref: refs/heads/main\n');
    mockSpawn = vi.fn().mockReturnValueOnce(child(9505));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'owner:vigil', workspace, sessionId: 'vigil-commit', ccModel: 'opus', ccWriteBoundary: true,
      repoAccess: { commitRepos: [repo], allowedDomains: ['github.com', 'api.github.com'] } });
    const args = mockSpawn.mock.calls[0][1] as string[];
    const settings = JSON.parse(args[args.lastIndexOf('--settings') + 1]);
    expect(settings.sandbox.filesystem.allowWrite).toEqual(expect.arrayContaining([join(repo, '.git', 'index'), join(repo, '.git', 'objects')]));
    expect(settings.sandbox.filesystem.allowWrite).not.toContain(join(repo, '.git'));
    expect(settings.sandbox.filesystem.denyWrite).toEqual(expect.arrayContaining(
      [join(repo, '.git', 'hooks'), join(repo, '.git', 'config')]));
    expect(settings.sandbox.network).toEqual({ allowedDomains: ['github.com', 'api.github.com'] });
    expect(boundaryHook(settings).args[1]).not.toContain(join(repo, '.git'));
    const prompt = args[args.indexOf('--append-system-prompt') + 1];
    expect(prompt).toContain(`可提交的仓库：${repo}`);
    expect(prompt).toContain('放行出网的域名：github.com、api.github.com');
    // An entry that is not a repository root refuses the start.
    mockSpawn = vi.fn().mockReturnValue(child(9506));
    await expect(pool.spawn({ tenantId: 'owner:vigil-2', workspace, sessionId: 'vigil-commit-2', ccModel: 'opus',
      ccWriteBoundary: true, repoAccess: { commitRepos: [workspace] } })).rejects.toThrow('not a repository root');
    expect(mockSpawn).not.toHaveBeenCalled();
    rmSync(workspace, { recursive: true, force: true });
    rmSync(repo, { recursive: true, force: true });
  });

  it('keeps standing read grants out of the write roots under the boundary', async () => {
    const counterpart = mkdtempSync(join(tmpdir(), 'vigil-space-'));
    standing.mockResolvedValue(new Map([['vigil-33', [{ path: counterpart, mode: 'read' as const, standing: true as const }]]]));
    mockSpawn = vi.fn().mockReturnValueOnce(child(9504));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'xb:vigil-33', workspace: dir, sessionId: 'vigil-33-bounded', ccModel: 'opus',
      harnessAgentId: 'vigil-33', ccWriteBoundary: true });
    const args = mockSpawn.mock.calls[0][1] as string[];
    expect(args[args.indexOf('--append-system-prompt') + 1]).toContain(`常驻授权：${counterpart}/（只读`);
    expect(args.filter((arg, index) => args[index - 1] === '--add-dir')).not.toContain(counterpart);
    const settings = JSON.parse(args[args.lastIndexOf('--settings') + 1]);
    expect(settings.sandbox.filesystem.allowWrite).not.toContain(realpathSync(counterpart));
    rmSync(counterpart, { recursive: true, force: true });
  });

  it('refuses to start a bounded session whose settings widen writes', async () => {
    const workspace = mkdtempSync(join(tmpdir(), 'vigil-xb-space-'));
    mkdirSync(join(workspace, '.claude'));
    writeFileSync(join(workspace, '.claude', 'settings.local.json'),
      JSON.stringify({ permissions: { additionalDirectories: ['/srv/shared'] } }));
    mockSpawn = vi.fn().mockReturnValue(child(9503));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await expect(pool.spawn({ tenantId: 'xb:vigil-xb', workspace, sessionId: 'vigil-xb-refused', ccModel: 'opus',
      ccWriteBoundary: true })).rejects.toThrow('permissions.additionalDirectories');
    expect(mockSpawn).not.toHaveBeenCalled();
    rmSync(workspace, { recursive: true, force: true });
  });

  it('leaves Agents without ccWriteBoundary unchanged', async () => {
    mockSpawn = vi.fn().mockReturnValueOnce(child(9502));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'owner:pulse', workspace: dir, sessionId: 'pulse-no-boundary', ccModel: 'opus' });
    const args = mockSpawn.mock.calls[0][1] as string[];
    expect(JSON.stringify(args)).not.toContain('"sandbox"');
    expect(JSON.stringify(args)).not.toContain('cc-write-boundary.mjs');
    expect(JSON.stringify(args)).not.toContain('NODE_USE_ENV_PROXY');
    expect(JSON.stringify(args)).not.toContain('CODEX_CA_CERTIFICATE');
  });

  it('opens the workspaces the kernel allocated to the held WIs and closes them when the readback drops them', async () => {
    const workspace = mkdtempSync(join(tmpdir(), 'vigil-xb-space-'));
    const managed = realpathSync(mkdtempSync(join(tmpdir(), 'managed-')));
    const path = join(managed, 'wi_1', 'workspace.op_1.0');
    const admin = join(managed, 'repo.git', 'worktrees', 'workspace.op_1.0');
    mkdirSync(path, { recursive: true });
    mkdirSync(admin, { recursive: true });
    const allocated = { workItemId: 'wi_1', resourceId: 'workspace.op_1.0', path,
      write: [path, admin], deny: [join(path, '.git'), join(admin, 'config.worktree')] };
    mockSpawn = vi.fn().mockReturnValueOnce(child(9601)).mockReturnValueOnce(child(9602))
      .mockReturnValueOnce(child(9603));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'xb:vigil-xb', workspace, sessionId: 'vigil-xb-allocated', ccModel: 'opus',
      ccWriteBoundary: true });
    const settingsOf = (call: number) => {
      const args = mockSpawn.mock.calls[call][1] as string[];
      return { args, settings: JSON.parse(args[args.lastIndexOf('--settings') + 1]) };
    };
    expect(settingsOf(0).settings.sandbox.filesystem.allowWrite).not.toContain(path);

    // The session now holds a WI whose workspace is ready: the same session resumes with it open.
    access.mockResolvedValue({ access: [], standing: [], workspaces: [allocated] });
    await pool.send('xb:vigil-xb', { type: 'human', content: 'edit in the workspace' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(2);
    const { args, settings } = settingsOf(1);
    const roots = sessionRoots(settings.sandbox.filesystem.allowWrite as string[]);
    expect(roots).toEqual(expect.arrayContaining([path, admin]));
    // The kernel's denials join the policy paths, which still hold inside every new root.
    expect(settings.sandbox.filesystem.denyWrite).toEqual(expect.arrayContaining([
      ...allocated.deny, join(path, '.claude'), join(path, '.git', 'hooks'), join(path, '.git', 'config')]));
    expect(boundaryHook(settings).args.slice(1)).toEqual(
      [JSON.stringify(roots), JSON.stringify(allocated.deny)]);
    expect(args.filter((arg, index) => args[index - 1] === '--add-dir')).toEqual([path]);
    expect(args[args.indexOf('--append-system-prompt') + 1]).toContain(`内核分配的工作区（可读写）：${path}/（wi_1 的 workspace.op_1.0；`);

    // An unavailable readback keeps the current boundary; it never opens anything new.
    access.mockRejectedValue(new Error('session_access_unavailable'));
    pool.get('xb:vigil-xb')!.state = 'ready';
    await pool.send('xb:vigil-xb', { type: 'human', content: 'readback down' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(2);

    // Retired, or no longer held: the kernel stops naming it and the session resumes without it.
    access.mockResolvedValue({ access: [], standing: [], workspaces: [] });
    pool.get('xb:vigil-xb')!.state = 'ready';
    await pool.send('xb:vigil-xb', { type: 'human', content: 'after retirement' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(3);
    expect(settingsOf(2).settings.sandbox.filesystem.allowWrite).not.toContain(path);
    expect(settingsOf(2).args[settingsOf(2).args.indexOf('--append-system-prompt') + 1]).not.toContain('内核分配的工作区（可读写）');
    rmSync(workspace, { recursive: true, force: true });
    rmSync(managed, { recursive: true, force: true });
  });

  it('opens no allocated workspace when a new session cannot read its access back', async () => {
    const workspace = mkdtempSync(join(tmpdir(), 'vigil-xb-space-'));
    mockSpawn = vi.fn().mockReturnValueOnce(child(9611));
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    await pool.spawn({ tenantId: 'xb:vigil-xb', workspace, sessionId: 'vigil-xb-unread', ccModel: 'opus',
      ccWriteBoundary: true });
    access.mockRejectedValue(new Error('session_access_unavailable'));
    await pool.send('xb:vigil-xb', { type: 'human', content: 'first' }).catch(() => {});
    expect(mockSpawn).toHaveBeenCalledTimes(1);
    const args = mockSpawn.mock.calls[0][1] as string[];
    const roots = sessionRoots(JSON.parse(args[args.lastIndexOf('--settings') + 1]).sandbox.filesystem.allowWrite as string[]);
    expect(roots).toHaveLength(2);
    rmSync(workspace, { recursive: true, force: true });
  });

  it('a shutdown while a turn waits for its access readback records it for resume; the receipt came first, nothing reaches the process', async () => {
    const proc = child(9401);
    mockSpawn = vi.fn().mockReturnValueOnce(proc);
    const sessions: Record<string, PersistedSession> = {};
    const state = {
      flush: vi.fn(),
      getSession: (key: string) => sessions[key],
      getAllSessions: () => sessions,
      updateSession: (key: string, patch: Partial<PersistedSession>) => { sessions[key] = { ...sessions[key]!, ...patch }; },
    };
    const interrupted = vi.fn();
    pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print', onShutdownInterrupt: interrupted,
      onShutdownQueued: (tenantId, turns) => { persistQueuedTurns(state, turns.map(turn => ({ tenantId, runtime: 'cc', ...turn })), Date.now()); } });
    const barrier = createMaintenanceBarrier();
    const runtime = createConversationRuntimeManager({ barrier });
    runtime.register(createPoolConversationAdapter(pool));
    await runtime.spawn({ tenantId: 'owner:hestia', workspace: dir, sessionId: 'hestia-window', ccModel: 'opus', runtime: 'cc' } as never);
    sessions['owner:hestia'] = { poolKey: 'owner:hestia', agentId: 'hestia', sessionId: 'hestia-window', turnCount: 0, maxTurns: 9,
      lastActivity: Date.now(), status: 'active' };
    const written: string[] = [];
    proc.stdin.on('data', (chunk: Buffer) => written.push(chunk.toString()));
    let releaseAccess!: () => void;
    access.mockImplementation(() => new Promise(resolve => { releaseAccess = () => resolve([]); }));

    const receipts: string[] = [];
    let settled = false;
    const sent = runtime.send('owner:hestia', { type: 'human', content: 'during readback' },
      { onAccepted: () => receipts.push('accepted') }).then(() => { settled = true; });
    await vi.waitFor(() => expect(access).toHaveBeenCalled());
    // Still preparing its dispatch: already accepted, so its channel may let go.
    expect(receipts).toEqual(['accepted']);
    expect(pool.get('owner:hestia')!.state).toBe('ready');

    // Shutdown order of index.ts: barrier closed, then the runtimes.
    barrier.close(turn => { persistQueuedTurns(state, [turn], Date.now()); });
    runtime.emitShutdown();
    expect(interrupted).not.toHaveBeenCalled();
    expect(sessions['owner:hestia']!.pendingMaintenanceTurns?.map((turn: { message: StreamJsonMessage }) => turn.message.content))
      .toEqual(['during readback']);

    releaseAccess();
    await sent;
    expect(settled).toBe(true);
    expect(written.join('')).not.toContain('during readback');
    expect(sessions['owner:hestia']!.pendingMaintenanceTurns).toHaveLength(1);
    runtime.dispose();
    rmSync(dir, { recursive: true, force: true });
  });

  describe('request_compact confirmed in a turn that also changed the session access', () => {
    const SESSION = 'compact-across-access';
    const line = (record: unknown) => `${JSON.stringify(record)}\n`;
    const server = { type: 'stdio' as const, command: '/reviewed/python', args: ['/release/request-purpose.py', '--host', 'cc'] };
    const mcp: CcSessionWiMcp = { server, compactServer: { ...server, args: [...server.args, '--request-compact'] } };
    const request = (note: string) => line({ type: 'assistant', session_id: SESSION, message: { id: 'msg-1', stop_reason: 'tool_use',
      content: [{ type: 'tool_use', id: 'toolu_1', name: CC_COMPACT_TOOL, input: { note } }] } })
      + line({ type: 'user', session_id: SESSION, message: { role: 'user',
        content: [{ type: 'tool_result', tool_use_id: 'toolu_1', is_error: false, content: [{ type: 'text', text: '已受理' }] }] } });
    const result = (session = SESSION) => line({ type: 'result', subtype: 'success', is_error: false, session_id: session });
    const written = (proc: ReturnType<typeof child>) => { const out: string[] = [];
      proc.stdin.on('data', (chunk: Buffer) => out.push(chunk.toString()));
      return () => out.join('').split('\n').filter(Boolean).map(raw => String(JSON.parse(raw).message?.content)); };

    async function requestingTurn(resultSession?: string) {
      const workspace = mkdtempSync(join(tmpdir(), 'compact-access-'));
      const before = child(9701), after = child(9702);
      const oldInput = written(before), newInput = written(after);
      mockSpawn = vi.fn().mockReturnValueOnce(before).mockReturnValueOnce(after);
      pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print', sessionWiMcp: mcp });
      const runtime = createConversationRuntimeManager();
      runtime.register(createPoolConversationAdapter(pool));
      runtime.on('error', () => {});
      access.mockResolvedValue([]);
      const spawned = runtime.spawn({ tenantId: 'owner:amanda', runtime: 'cc', workspace, sessionId: SESSION, ccModel: 'opus' });
      before.stdout.write(line({ type: 'system', subtype: 'init', session_id: SESSION }));
      await spawned;
      void runtime.send('owner:amanda', { type: 'human', content: 'turn A' });
      await vi.waitFor(() => expect(oldInput().some(text => text.includes('turn A'))).toBe(true));
      // In the same turn the Agent grants itself a path (effective next turn) and asks for a compaction.
      access.mockResolvedValue([{ path: workspace, mode: 'read' }]);
      before.stdout.write(request('保留 WI 与下一步') + result(resultSession));
      return { workspace, before, after, oldInput, newInput, runtime };
    }

    it('runs /compact with the note in the requesting process before the access reopens the session', async () => {
      const { workspace, before, after, oldInput, newInput, runtime } = await requestingTurn();
      await vi.waitFor(() => expect(oldInput().filter(text => text.startsWith('/compact'))).toEqual(['/compact 保留 WI 与下一步']));
      expect(mockSpawn).toHaveBeenCalledTimes(1);
      before.stdout.write(line({ type: 'system', subtype: 'compact_boundary', compact_metadata: { trigger: 'manual' } }) + result());
      // The continuation turn reads the access and follows the same session into the reopened process.
      after.stdout.write(line({ type: 'system', subtype: 'init', session_id: SESSION }));
      await vi.waitFor(() => expect(newInput().some(text => text.includes(COMPACT_CONTINUE_PROMPT))).toBe(true));
      expect(oldInput().some(text => text.includes(COMPACT_CONTINUE_PROMPT))).toBe(false);
      after.stdout.write(result());
      // The next human turn reaches the same reopened session.
      void runtime.send('owner:amanda', { type: 'human', content: 'turn B' });
      await vi.waitFor(() => expect(newInput().some(text => text.includes('turn B'))).toBe(true));
      const args = mockSpawn.mock.calls[1][1] as string[];
      // The same session (--resume, or --session-id while the fixture has no transcript on disk).
      expect(args).toContain(SESSION);
      expect(args.filter((arg, index) => args[index - 1] === '--add-dir')).toContain(workspace);
      expect(newInput().filter(text => text.startsWith('/compact'))).toEqual([]);
      runtime.dispose();
      rmSync(workspace, { recursive: true, force: true });
    });

    it('a human turn sent while /compact runs waits for it, then reads the access and reaches the reopened session', async () => {
      const { workspace, before, after, oldInput, newInput, runtime } = await requestingTurn();
      await vi.waitFor(() => expect(oldInput().filter(text => text.startsWith('/compact'))).toEqual(['/compact 保留 WI 与下一步']));
      // Turn B arrives while the compaction runs: it queues behind it.
      after.stdout.write(line({ type: 'system', subtype: 'init', session_id: SESSION }));
      void runtime.send('owner:amanda', { type: 'human', content: 'turn B' });
      await new Promise(resolve => setTimeout(resolve, 50));
      expect(oldInput().some(text => text.includes('turn B'))).toBe(false);
      expect(mockSpawn).toHaveBeenCalledTimes(1);
      before.stdout.write(line({ type: 'system', subtype: 'compact_boundary', compact_metadata: { trigger: 'manual' } }) + result());
      await vi.waitFor(() => expect(newInput().some(text => text.includes('turn B'))).toBe(true));
      expect(oldInput().some(text => text.includes('turn B'))).toBe(false);
      const args = mockSpawn.mock.calls[1][1] as string[];
      expect(args).toContain(SESSION);
      expect(args.filter((arg, index) => args[index - 1] === '--add-dir')).toContain(workspace);
      runtime.dispose();
      rmSync(workspace, { recursive: true, force: true });
    });

    for (const queued of [true, false]) it(`a ${queued ? 'queued' : 'direct'} human turn whose readback outlives its process reaches the replacement`, async () => {
      const { workspace, before, after, oldInput, newInput, runtime } = await requestingTurn();
      const third = child(9703), thirdInput = written(third);
      mockSpawn.mockReturnValueOnce(third);
      await vi.waitFor(() => expect(oldInput().filter(text => text.startsWith('/compact'))).toEqual(['/compact 保留 WI 与下一步']));
      // Turn B's readback is held until the process it was read for has gone.
      let releaseReadback!: () => void;
      const holdReadback = () => access.mockImplementationOnce(() => new Promise(resolve => { releaseReadback = () => resolve([]); }));
      const compactEnds = () => before.stdout.write(
        line({ type: 'system', subtype: 'compact_boundary', compact_metadata: { trigger: 'manual' } }) + result());
      if (queued) {
        holdReadback();
        void runtime.send('owner:amanda', { type: 'human', content: 'turn B' });
        await new Promise(resolve => setTimeout(resolve, 30));
        compactEnds();
      } else {
        // With nothing queued the continuation turn goes first; its readback finds no change and it
        // runs to its result in the same process.
        access.mockResolvedValueOnce([]);
        holdReadback();
        compactEnds();
        await vi.waitFor(() => expect(oldInput().some(text => text.includes(COMPACT_CONTINUE_PROMPT))).toBe(true));
        before.stdout.write(result());
        await new Promise(resolve => setTimeout(resolve, 30));
        void runtime.send('owner:amanda', { type: 'human', content: 'turn B' });
      }
      await vi.waitFor(() => expect(releaseReadback).toBeTypeOf('function'));
      // The old CC exits; Relay resumes the same session in a replacement, which comes up idle.
      before.emit('exit', 1, null);
      await vi.waitFor(() => expect(mockSpawn).toHaveBeenCalledTimes(2));
      after.stdout.write(line({ type: 'system', subtype: 'init', session_id: SESSION }));
      await new Promise(resolve => setTimeout(resolve, 50));
      releaseReadback();
      // B is read again for the process now current and written once, never to the exited one.
      third.stdout.write(line({ type: 'system', subtype: 'init', session_id: SESSION }));
      const delivered = () => [...newInput(), ...thirdInput()].filter(text => text.includes('turn B'));
      await vi.waitFor(() => expect(delivered()).toHaveLength(1), { timeout: 3000 });
      expect(oldInput().some(text => text.includes('turn B'))).toBe(false);
      const last = mockSpawn.mock.calls.at(-1)![1] as string[];
      expect(last.filter((arg, index) => last[index - 1] === '--add-dir')).toContain(workspace);
      runtime.dispose();
      rmSync(workspace, { recursive: true, force: true });
    });

    for (const [ending, error] of [['restart budget is spent', 'CC process crashed unrecoverably'],
      ['replacement fails to start', 'CC restart failed after crash']] as const)
      for (const queuedB of [true, false]) it(`when the ${ending}, a ${queuedB ? 'drained' : 'direct'} turn still reading its access ends as the queue behind it does`, async () => {
        const workspace = mkdtempSync(join(tmpdir(), 'readback-terminal-'));
        const first = child(9801), late = child(9802);
        const input: string[] = [];
        first.stdin.on('data', (chunk: Buffer) => input.push(chunk.toString()));
        late.stdin.on('data', (chunk: Buffer) => input.push(chunk.toString()));
        mockSpawn = vi.fn().mockReturnValueOnce(first);
        if (ending === 'replacement fails to start') mockSpawn.mockImplementationOnce(() => { throw new Error('spawn failed'); });
        mockSpawn.mockReturnValue(late);
        pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print',
          maxRestartsPerHour: ending === 'restart budget is spent' ? 0 : 3 });
        await pool.spawn({ tenantId: 'owner:ended', workspace, sessionId: 'ended-session', ccModel: 'opus' });
        access.mockResolvedValue([]);
        const outcome = (sent: Promise<void>) => sent.then(() => 'written', (e: Error) => e.message);
        let releaseReadback!: () => void;
        const holdReadback = () => access.mockImplementationOnce(() => new Promise(resolve => { releaseReadback = () => resolve([]); }));
        let b: Promise<string>;
        if (queuedB) {
          void pool.send('owner:ended', { type: 'human', content: 'turn A' }).catch(() => {});
          await vi.waitFor(() => expect(input.join('')).toContain('turn A'));
          b = outcome(pool.send('owner:ended', { type: 'human', content: 'turn B' }));
          holdReadback();
          first.stdout.write(`${JSON.stringify({ type: 'result', subtype: 'success', is_error: false, session_id: 'ended-session' })}\n`);
        } else {
          holdReadback();
          b = outcome(pool.send('owner:ended', { type: 'human', content: 'turn B' }));
        }
        await vi.waitFor(() => expect(releaseReadback).toBeTypeOf('function'));
        const c = outcome(pool.send('owner:ended', { type: 'human', content: 'turn C' }));
        first.emit('exit', 1, null);
        await expect(c).resolves.toBe(error);
        // The readback returns after the end: B ends the same way and is not queued again.
        releaseReadback();
        await expect(b).resolves.toBe(error);
        await pool.spawn({ tenantId: 'owner:ended', workspace, sessionId: 'ended-session', ccModel: 'opus' });
        await new Promise(resolve => setTimeout(resolve, 50));
        expect(input.join('')).not.toContain('turn B');
        expect(input.join('')).not.toContain('turn C');
        rmSync(workspace, { recursive: true, force: true });
      });

    it('drops the request, with a warn naming the session and reason, when the turn names another session', async () => {
      const warn = vi.spyOn(console, 'warn');
      const { workspace, oldInput, newInput, runtime } = await requestingTurn('another-session');
      await vi.waitFor(() => expect(warn).toHaveBeenCalledWith(expect.objectContaining({
        tenant: 'owner:amanda', session: SESSION, msg: 'request_compact dropped', reason: 'session_changed' })));
      await new Promise(resolve => setTimeout(resolve, 50));
      expect([...oldInput(), ...newInput()].filter(text => text.startsWith('/compact'))).toEqual([]);
      runtime.dispose();
      rmSync(workspace, { recursive: true, force: true });
    });
  });
});
