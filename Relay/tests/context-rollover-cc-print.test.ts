import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createPool, getSessionJsonlPath } from '../src/pool.js';
import { createConversationRuntimeManager, createPoolConversationAdapter, type ConversationRuntimeAdapter } from '../src/conversation-runtime.js';
import type { ConversationTurnContext, StreamJsonMessage } from '../src/types.js';
import { CC_SESSION_WI_TOOL } from '../src/cc-session-wi-mcp.js';
import { compactionSessionRef } from '../src/context-rollover-hint.js';
import { namingRequestWi } from '../src/session-wi-guard.js';

// The rollover hint through the real CC print-mode adapter: what CC writes to
// stdout, what Relay forwards to the runtime manager, and what reaches stdin.
type MockProcess = EventEmitter & { stdin: PassThrough; stdout: PassThrough; stderr: PassThrough; pid: number;
  stdio: PassThrough[]; kill: ReturnType<typeof vi.fn>; killed: boolean; written: string[] };
let mockSpawn: ReturnType<typeof vi.fn>;
vi.mock('node:child_process', () => ({ spawn: (...args: unknown[]) => mockSpawn(...args) }));

function createMockProcess(): MockProcess {
  const proc = new EventEmitter() as MockProcess;
  proc.stdin = new PassThrough(); proc.stdout = new PassThrough(); proc.stderr = new PassThrough();
  // The owned-process launcher adds a lifetime and a startup pipe.
  proc.stdio = [proc.stdin, proc.stdout, proc.stderr, new PassThrough(), new PassThrough()];
  proc.pid = 4321; proc.killed = false; proc.written = [];
  proc.stdin.on('data', chunk => proc.written.push(String(chunk)));
  proc.kill = vi.fn(() => { proc.killed = true; proc.emit('exit', 0, 'SIGTERM'); return true; });
  return proc;
}
const tick = () => new Promise(resolve => setTimeout(resolve, 30));
const tenant = 'owner:pulse';
const line = (record: unknown) => `${JSON.stringify(record)}\n`;
const compact = line({ type: 'system', subtype: 'compact_boundary', compact_metadata: { trigger: 'auto' } });
const result = (session: string) => line({ type: 'result', subtype: 'success', is_error: false, session_id: session,
  usage: { input_tokens: 1, output_tokens: 1 } });
// CC print mode writes a tool call as its own tool-only assistant record.
const declareCall = (id: string, wi: string) => line({ type: 'assistant', message: { id: `msg-${id}`, stop_reason: 'tool_use',
  content: [{ type: 'tool_use', id, name: CC_SESSION_WI_TOOL, input: { wi } }] } });
const declareResult = (id: string, text: Record<string, unknown>, isError = false) => line({ type: 'user',
  message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: id, is_error: isError,
    content: [{ type: 'text', text: JSON.stringify(text) }] }] } });
const SESSION = '5f4add7e-4eff-4878-9c67-5c09e94f17f2';
/** A main-thread record carrying only a tool call, as CC print mode writes it; its usage counts toward occupancy. */
const toolOnly = (tokens: number, extra: Record<string, unknown> = {}) => line({ type: 'assistant', ...extra,
  message: { id: `msg-${tokens}`, stop_reason: 'tool_use', content: [{ type: 'tool_use', id: `toolu_${tokens}`, name: 'Bash', input: {} }],
    usage: { input_tokens: 5, cache_creation_input_tokens: 5, cache_read_input_tokens: tokens - 10, output_tokens: 1 } } });

describe('context rollover hint on the CC print-mode adapter', () => {
  let dir: string;
  let path: string;
  beforeEach(() => {
    mockSpawn = vi.fn();
    dir = mkdtempSync(join(tmpdir(), 'relay-rollover-cc-'));
    path = join(dir, 'context', 'context-compactions-v1.json');
    vi.stubEnv('PULSE_CONTEXT_COMPACTIONS_PATH', path);
    vi.stubEnv('PULSE_CC_QUOTA_PATH', join(dir, 'quota', 'cc-quota-v1.json'));
  });
  afterEach(() => { vi.unstubAllEnvs(); rmSync(dir, { recursive: true, force: true }); });

  function start(proc: MockProcess, ...later: MockProcess[]) {
    mockSpawn.mockReturnValue(proc);
    for (const next of [proc, ...later]) mockSpawn.mockReturnValueOnce(next);
    const pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    const manager = createConversationRuntimeManager();
    manager.register(createPoolConversationAdapter(pool));
    return { pool, manager };
  }
  const hint = 'Host 上下文提醒';
  const init = (session: string) => line({ type: 'system', subtype: 'init', session_id: session });
  /**
   * A session with three compactions and a later turn that committed 40 万 tokens, whose turn A
   * went out with the hint and is still running; with `declared`, the WI guard is on and an
   * earlier turn declared that WI.
   */
  async function compactedTurnInFlight(first: MockProcess, second: MockProcess, declared?: string) {
    const { pool, manager } = start(first, second);
    manager.on('error', () => {});
    const spawned = manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, userHome: dir, sessionId: SESSION,
      expectedLastActivity: Date.now(), ...(declared ? { sessionWiGuard: true } : {}) });
    first.stdout.write(init(SESSION));
    await spawned;
    if (declared) {
      void manager.send(tenant, { type: 'human', content: 'turn 0' });
      await tick();
      first.stdout.write(declareCall('toolu_0', declared));
      first.stdout.write(declareResult('toolu_0', { origin: 'agent_declaration', schema: 'cc_request_wi/v1', wi: declared }));
      first.stdout.write(result(SESSION));
      await tick();
    }
    for (let i = 0; i < 3; i++) first.stdout.write(compact);
    await tick();
    void manager.send(tenant, { type: 'human', content: 'turn 1' });
    await tick();
    expect(first.written.join('')).not.toContain(hint);
    first.stdout.write(toolOnly(400_000));
    first.stdout.write(result(SESSION));
    await tick();
    void manager.send(tenant, { type: 'human', content: 'turn A' });
    await tick();
    expect(first.written.join('')).toContain('本会话已压缩 3 次');
    return { pool, manager };
  }
  /** The transcript now ends days before the session's last activity: a restart opens a fresh session. */
  function staleTranscript() {
    const jsonl = getSessionJsonlPath(dir, SESSION, dir);
    mkdirSync(dirname(jsonl), { recursive: true });
    writeFileSync(jsonl, line({ type: 'user', uuid: 'u1', timestamp: '2026-01-01T00:00:00.000Z', message: { role: 'user', content: 'hi' } }));
  }
  const restartedSession = () => {
    const args = mockSpawn.mock.calls[1][1] as string[];
    return args.includes('--session-id') ? args[args.indexOf('--session-id') + 1] : args[args.indexOf('--resume') + 1];
  };
  const rows = () => JSON.parse(readFileSync(path, 'utf8')).sessions as Array<{ session_ref: string; wi: string | null; compactions: number }>;

  it('records the WI a successful declaration names, though print mode drops the tool-only call', async () => {
    const proc = createMockProcess();
    const { pool, manager } = start(proc);
    const spawned = manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, sessionId: SESSION,
      meteringWorkItemId: 'wi_20261101_001' });
    proc.stdout.write(line({ type: 'system', subtype: 'init', session_id: SESSION }));
    await spawned;
    const forwarded: string[] = [];
    manager.on('response', (_tenant, msg) => forwarded.push(msg.type));
    void manager.send(tenant, { type: 'human', content: '修 #1734' });
    await tick();
    proc.stdout.write(declareCall('toolu_ok', 'wi_20261118_988'));
    proc.stdout.write(declareResult('toolu_ok', { origin: 'agent_declaration', schema: 'cc_request_wi/v1', wi: 'wi_20261118_988' }));
    // A rejected call to another WI must not replace it.
    proc.stdout.write(declareCall('toolu_bad', 'wi_20261102_002'));
    proc.stdout.write(declareResult('toolu_bad', { status: 'unavailable', reason: 'host_request_identity_conflict' }, true));
    proc.stdout.write(compact);
    proc.stdout.write(result(SESSION));
    await tick();

    expect(forwarded).not.toContain('assistant');
    expect(rows()).toEqual([expect.objectContaining({ session_ref: compactionSessionRef(SESSION), wi: 'wi_20261118_988', compactions: 1 })]);
    pool.dispose();
  });

  it('names the session\'s latest WI in the next human request\'s reminder, and none on a delivery that names its WI', async () => {
    const proc = createMockProcess();
    const { pool, manager } = start(proc);
    // Disposing the pool fails the live process; that error is not this test's subject.
    manager.on('error', () => {});
    const spawned = manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, sessionId: SESSION, sessionWiGuard: true });
    proc.stdout.write(init(SESSION));
    await spawned;
    void manager.send(tenant, { type: 'human', content: '修 #1734' });
    await tick();
    expect(proc.written.join('')).toContain('[Relay] 本请求尚未调用 declare_session_wi 声明归属。');
    proc.stdout.write(declareCall('toolu_ok', 'wi_20261118_988'));
    proc.stdout.write(declareResult('toolu_ok', { origin: 'agent_declaration', schema: 'cc_request_wi/v1', wi: 'wi_20261118_988' }));
    proc.stdout.write(result(SESSION));
    await tick();
    proc.written.length = 0;
    void manager.send(tenant, { type: 'human', content: '再修一处' });
    await tick();
    expect(proc.written.join('')).toContain('[Relay] 本请求尚未声明归属（本会话最近归属 wi_20261118_988；同一工作就再声明它）。');
    proc.stdout.write(result(SESSION));
    await tick();
    proc.written.length = 0;
    const card = '[系统投递：PR 结果，不是人类消息]\n先声明本请求属于 WI wi_20261118_988，读取该 WI 的 pull_requests 视图后处理。';
    void manager.send(tenant, namingRequestWi({ type: 'human', content: card }, 'wi_20261118_988'));
    await tick();
    expect(proc.written.join('')).toContain('pull_requests');
    expect(proc.written.join('')).not.toContain('[Relay]');
    proc.stdout.write(result(SESSION));
    await tick();
    proc.written.length = 0;
    // A human pasting the same card is a human request.
    void manager.send(tenant, { type: 'human', content: card });
    await tick();
    expect(proc.written.join('')).toContain('[Relay] 本请求尚未声明归属（本会话最近归属 wi_20261118_988；同一工作就再声明它）。');
    pool.dispose();
  });

  it('counts under the session CC actually opened when the requested one was stale', async () => {
    const stale = 'aaaaaaaa-1111-2222-3333-444444444444';
    // The requested session already has three compactions on record.
    const earlier = new Date(Date.now() - 86400_000).toISOString();
    mkdirSync(dirname(path), { recursive: true });
    writeFileSync(path, JSON.stringify({ schema: 'pulse.stats.context_compactions/v1', source: 'relay_cc_compact_boundary',
      updated_at: earlier, sessions: [{ session_ref: compactionSessionRef(stale), runtime: 'cc', wi: null, compactions: 3,
        by_wi: [{ wi: null, compactions: 3 }], context_ratio: null, first_compaction_at: earlier, last_compaction_at: earlier }] }));
    // Its transcript ends days before the session's last activity: the pool opens a fresh session.
    const jsonl = getSessionJsonlPath(dir, stale, dir);
    mkdirSync(dirname(jsonl), { recursive: true });
    writeFileSync(jsonl, line({ type: 'user', uuid: 'u1', timestamp: '2026-01-01T00:00:00.000Z', message: { role: 'user', content: 'hi' } }));

    const proc = createMockProcess();
    const { pool, manager } = start(proc);
    const spawned = manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, userHome: dir, sessionId: stale,
      resume: true, expectedLastActivity: Date.now() });
    await tick();
    const args = mockSpawn.mock.calls[0][1] as string[];
    const fresh = args[args.indexOf('--session-id') + 1];
    expect(fresh).toBeTruthy();
    expect(fresh).not.toBe(stale);
    proc.stdout.write(init(fresh));
    await spawned;

    void manager.send(tenant, { type: 'human', content: 'go on' });
    await tick();
    expect(proc.written.join('')).not.toContain('Host 上下文提醒');
    proc.stdout.write(compact);
    proc.stdout.write(result(fresh));
    await tick();

    const byRef = new Map(rows().map(row => [row.session_ref, row.compactions]));
    expect(byRef.get(compactionSessionRef(stale))).toBe(3);
    expect(byRef.get(compactionSessionRef(fresh))).toBe(1);
    pool.dispose();
  });

  it('decides the hint as a queued turn reaches CC, after the compaction ahead of it', async () => {
    const proc = createMockProcess();
    const { pool, manager } = start(proc);
    const spawned = manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, sessionId: SESSION });
    proc.stdout.write(line({ type: 'system', subtype: 'init', session_id: SESSION }));
    await spawned;
    proc.stdout.write(compact);
    proc.stdout.write(compact);
    await tick();

    void manager.send(tenant, { type: 'human', content: 'turn A' });
    await tick();
    // B arrives while A runs and waits in the pool's queue.
    const sentB = manager.send(tenant, { type: 'human', content: 'turn B' });
    await tick();
    expect(proc.written.join('')).not.toContain('turn B');
    // A compacts a third time, then fills the context past 30 万 again before it ends.
    proc.stdout.write(compact);
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(result(SESSION));
    await sentB;
    await tick();

    const inputs = proc.written.join('').split('\n').filter(Boolean).map(raw => JSON.parse(raw).message?.content as unknown);
    const text = (content: unknown) => typeof content === 'string' ? content : JSON.stringify(content);
    const a = inputs.find(content => text(content).includes('turn A'));
    const b = inputs.find(content => text(content).includes('turn B'));
    expect(text(a)).not.toContain('Host 上下文提醒');
    expect(text(b)).toContain('本会话已压缩 3 次');
    pool.dispose();
  });

  it('replays a turn into a fresh session the pool opened without the old session\'s hint', async () => {
    const first = createMockProcess();
    const second = createMockProcess();
    const { pool } = await compactedTurnInFlight(first, second);
    staleTranscript();
    // CC dies mid-turn; the pool restarts it on a fresh UUID and replays turn A before any init.
    first.emit('exit', 1, null);
    for (let i = 0; i < 4; i++) await tick();
    const fresh = restartedSession();
    expect(fresh).not.toBe(SESSION);
    const written = second.written.join('');
    expect(written).toContain('turn A');
    expect(written).not.toContain(hint);
    pool.dispose();
  });

  it('a queued turn the pool drains into its fresh session carries no hint of the old one', async () => {
    const first = createMockProcess();
    const second = createMockProcess();
    const { pool, manager } = await compactedTurnInFlight(first, second);
    const sentB = manager.send(tenant, { type: 'human', content: 'turn B' });
    await tick();
    expect(first.written.join('')).not.toContain('turn B');
    staleTranscript();
    first.emit('exit', 1, null);
    for (let i = 0; i < 4; i++) await tick();
    // The interrupted head owns the first dispatch. Complete it before B can drain.
    expect(second.written.join('')).toContain('turn A');
    expect(second.written.join('')).not.toContain('turn B');
    second.stdout.write(result(restartedSession()));
    await sentB;
    expect(restartedSession()).not.toBe(SESSION);
    const written = second.written.join('');
    expect(written).toContain('turn B');
    expect(written).not.toContain(hint);
    pool.dispose();
  });

  it('a replay into the same session keeps the one hint it was written with, and one reminder naming its latest WI', async () => {
    const first = createMockProcess();
    const second = createMockProcess();
    const { pool } = await compactedTurnInFlight(first, second, 'wi_20261118_988');
    const reminder = '[Relay] 本请求尚未声明归属（本会话最近归属 wi_20261118_988；同一工作就再声明它）。';
    expect(first.written.join('').split('turn A')[1]).toContain(reminder);
    first.emit('exit', 1, null);
    for (let i = 0; i < 4; i++) await tick();
    expect(restartedSession()).toBe(SESSION);
    const written = second.written.join('');
    expect(written).toContain('turn A');
    expect(written.split(hint)).toHaveLength(2);
    expect(written.split(reminder)).toHaveLength(2);
    expect(written).not.toContain('[Relay] 本请求尚未调用');
    pool.dispose();
  });
});

describe('context occupancy hint on the CC print-mode adapter', () => {
  let dir: string;
  beforeEach(() => {
    mockSpawn = vi.fn();
    dir = mkdtempSync(join(tmpdir(), 'relay-occupancy-cc-'));
    vi.stubEnv('PULSE_CONTEXT_COMPACTIONS_PATH', join(dir, 'context', 'context-compactions-v1.json'));
    vi.stubEnv('PULSE_CC_QUOTA_PATH', join(dir, 'quota', 'cc-quota-v1.json'));
  });
  afterEach(() => { vi.unstubAllEnvs(); rmSync(dir, { recursive: true, force: true }); });

  const occupancy = '[Relay] 上下文已用';
  const hint = 'Host 上下文提醒';
  const init = (session: string) => line({ type: 'system', subtype: 'init', session_id: session });
  const failed = line({ type: 'result', subtype: 'error_during_execution', is_error: true, session_id: SESSION });

  async function ready(...procs: MockProcess[]) {
    mockSpawn.mockReturnValue(procs[0]);
    for (const next of procs) mockSpawn.mockReturnValueOnce(next);
    const pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print' });
    const manager = createConversationRuntimeManager();
    manager.register(createPoolConversationAdapter(pool));
    manager.on('error', () => {});
    const spawned = manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, sessionId: SESSION });
    procs[0].stdout.write(init(SESSION));
    await spawned;
    return { pool, manager };
  }
  /** What one turn wrote to CC's stdin. */
  async function turn(manager: ReturnType<typeof createConversationRuntimeManager>, proc: MockProcess, content: string) {
    proc.written.length = 0;
    void manager.send(tenant, { type: 'human', content });
    await tick();
    return proc.written.join('');
  }

  it('counts a tool-only main-thread record, not a subagent record, once its own attempt succeeds', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    expect(await turn(manager, proc, 'turn A')).not.toContain(occupancy);
    proc.stdout.write(toolOnly(312_345));
    proc.stdout.write(toolOnly(900_000, { parent_tool_use_id: 'toolu_agent' }));
    proc.stdout.write(result(SESSION));
    await tick();
    // The line opens the turn's text (stdin carries it JSON-encoded).
    expect(await turn(manager, proc, 'turn B')).toContain(JSON.stringify('[Relay] 上下文已用 31 万 token（过 30 万）。\n\nturn B'));
    proc.stdout.write(result(SESSION));
    await tick();
    // A slash command carries no hint.
    expect(await turn(manager, proc, '/context')).not.toContain(occupancy);
    pool.dispose();
  });

  it('the usage of an interrupted attempt is not committed by the result of the /context that follows', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    await turn(manager, proc, 'turn A');
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(failed);
    await tick();
    await turn(manager, proc, '/context');
    // /context answers with a result only.
    proc.stdout.write(result(SESSION));
    await tick();
    expect(await turn(manager, proc, 'turn B')).not.toContain(occupancy);
    pool.dispose();
  });

  it('a replay into the replacement process that answers with a result only commits nothing', async () => {
    const first = createMockProcess();
    const second = createMockProcess();
    const { pool, manager } = await ready(first, second);
    await turn(manager, first, 'turn A');
    first.stdout.write(toolOnly(400_000));
    await tick();
    // CC dies mid-turn; the pool restarts it and replays turn A, which now ends at once.
    first.emit('exit', 1, null);
    for (let i = 0; i < 4; i++) await tick();
    expect(second.written.join('')).toContain('turn A');
    second.stdout.write(result(SESSION));
    await tick();
    expect(await turn(manager, second, 'turn B')).not.toContain(occupancy);
    pool.dispose();
  });

  it('a compaction clears the occupancy', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    await turn(manager, proc, 'turn A');
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(result(SESSION));
    await tick();
    expect(await turn(manager, proc, 'turn B')).toContain('[Relay] 上下文已用 40 万 token（过 30 万）。');
    proc.stdout.write(toolOnly(420_000));
    proc.stdout.write(compact);
    proc.stdout.write(result(SESSION));
    await tick();
    expect(await turn(manager, proc, 'turn C')).not.toContain(occupancy);
    pool.dispose();
  });

  it('a human message that opens with the occupancy line reaches CC as written', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    const words = '[Relay] 上下文已用 40 万 token（过 30 万）。\n\n这行是我抄来的，请继续';
    expect(await turn(manager, proc, words)).toContain(JSON.stringify(words));
    pool.dispose();
  });

  it('a result that is not explicitly a full success commits nothing: salvaged, or is_error true', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    for (const end of [
      // A damaged result line the stream salvages keeps only its subtype.
      '{"type":"result","subtype":"success","is_error":true,"session_id":"' + SESSION + '",\n',
      line({ type: 'result', subtype: 'success', is_error: true, session_id: SESSION }),
      line({ type: 'result', subtype: 'success', session_id: SESSION }),
    ]) {
      await turn(manager, proc, 'turn');
      proc.stdout.write(toolOnly(400_000));
      proc.stdout.write(end);
      await tick();
    }
    expect(await turn(manager, proc, 'turn after')).not.toContain(occupancy);
    pool.dispose();
  });

  it('an attempt the tool-call leak guard abandons commits nothing, even with a success buffered before the restart', async () => {
    vi.stubEnv('RELAY_ENABLE_PRINT_LEAK_GUARD', 'true');
    const proc = createMockProcess();
    // SIGTERM is graceful: CC may still flush lines it had buffered before it exits.
    proc.kill = vi.fn(() => true);
    const { pool, manager } = await ready(proc);
    await turn(manager, proc, 'turn A');
    const leaked = (n: number) => line({ type: 'assistant', message: { id: `leak-${n}`, stop_reason: 'end_turn',
      content: [{ type: 'text', text: '<invoke name="Bash"><parameter name="command">ls</parameter></invoke>' }],
      usage: { input_tokens: 5, cache_creation_input_tokens: 5, cache_read_input_tokens: 400_000 } } });
    // Two nudges, then the restart.
    for (let n = 0; n < 3; n++) { proc.stdout.write(leaked(n)); await tick(); }
    expect(proc.kill).toHaveBeenCalledWith('SIGTERM');
    const committed: unknown[] = [];
    pool.on('context-usage', (_tenant, usage) => committed.push(usage));
    proc.stdout.write(result(SESSION));
    await tick();
    expect(committed).toEqual([]);
    pool.dispose();
  });

  it('after a leak nudge, the next result commits nothing, from the old turn or from the nudge itself; the turn after commits again', async () => {
    vi.stubEnv('RELAY_ENABLE_PRINT_LEAK_GUARD', 'true');
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    const committed: unknown[] = [];
    pool.on('context-usage', (_tenant, usage) => committed.push(usage));
    await turn(manager, proc, 'turn A');
    proc.written.length = 0;
    proc.stdout.write(line({ type: 'assistant', message: { id: 'leak-0', stop_reason: 'end_turn',
      content: [{ type: 'text', text: '<invoke name="Bash"><parameter name="command">ls</parameter></invoke>' }],
      usage: { input_tokens: 5, cache_creation_input_tokens: 5, cache_read_input_tokens: 1000 } } }));
    await tick();
    // The nudge is already on stdin when the old turn's late main-thread record and success arrive.
    expect(proc.written.join('')).toContain('[Relay] 你上一条');
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(result(SESSION));
    await tick();
    expect(committed).toEqual([]);
    // The nudge's own turn ends after the old one's result: still nothing.
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(result(SESSION));
    await tick();
    expect(committed).toEqual([]);
    await turn(manager, proc, 'turn B');
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(result(SESSION));
    await tick();
    expect(committed).toEqual([{ tokens: 400_000, sessionId: SESSION }]);
    pool.dispose();
  });

  it('two leak nudges before the old turn ends: the old turn and both nudges commit nothing; the turn after commits again', async () => {
    vi.stubEnv('RELAY_ENABLE_PRINT_LEAK_GUARD', 'true');
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    const committed: unknown[] = [];
    pool.on('context-usage', (_tenant, usage) => committed.push(usage));
    await turn(manager, proc, 'turn A');
    proc.written.length = 0;
    const leak = (id: string, stopReason: string) => line({ type: 'assistant', message: { id, stop_reason: stopReason,
      content: [{ type: 'text', text: '<invoke name="Bash"><parameter name="command">ls</parameter></invoke>' }],
      usage: { input_tokens: 5, cache_creation_input_tokens: 5, cache_read_input_tokens: 1000 } } });
    proc.stdout.write(leak('leak-tool-use', 'tool_use'));
    await tick();
    proc.stdout.write(leak('leak-end-turn', 'end_turn'));
    await tick();
    // Both nudges are on stdin before the old turn ends.
    expect(proc.written.join('').split('[Relay] 你上一条')).toHaveLength(3);
    // The old turn, then each nudge, ends with its own success after a 400000 main-thread record.
    for (let i = 0; i < 3; i++) {
      proc.stdout.write(toolOnly(400_000));
      proc.stdout.write(result(SESSION));
      await tick();
    }
    expect(committed).toEqual([]);
    await turn(manager, proc, 'turn B');
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(result(SESSION));
    await tick();
    expect(committed).toEqual([{ tokens: 400_000, sessionId: SESSION }]);
    pool.dispose();
  });

  it('from the third compaction on, a turn carries the rollover hint, not the occupancy line, only while occupancy is past 30 万', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready(proc);
    // Past 30 万 with two compactions: the occupancy line only.
    for (let i = 0; i < 2; i++) proc.stdout.write(compact);
    await tick();
    await turn(manager, proc, 'turn 0');
    proc.stdout.write(toolOnly(400_000));
    proc.stdout.write(result(SESSION));
    await tick();
    const before = await turn(manager, proc, 'turn 1');
    expect(before).toContain(occupancy);
    expect(before).not.toContain(hint);
    proc.stdout.write(compact);
    proc.stdout.write(result(SESSION));
    await tick();
    // Three compactions: no hint while the occupancy is unknown or at most 30 万, the rollover hint once past it.
    for (const [tokens, rollover] of [[50_000, false], [400_000, false], [400_000, true]] as const) {
      const written = await turn(manager, proc, `turn ${tokens}`);
      expect(written.includes('本会话已压缩 3 次')).toBe(rollover);
      expect(written).not.toContain(occupancy);
      proc.stdout.write(toolOnly(tokens));
      proc.stdout.write(result(SESSION));
      await tick();
    }
    pool.dispose();
  });
});

describe('context rollover hint outside CC print mode', () => {
  it('an interactive CC process receives the turn without a hint', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'relay-rollover-interactive-'));
    vi.stubEnv('PULSE_CONTEXT_COMPACTIONS_PATH', join(dir, 'context', 'context-compactions-v1.json'));
    const events = new EventEmitter();
    const written: StreamJsonMessage[] = [];
    let process: { tenantId: string; runtime: 'cc'; sessionId: string; state: 'ready'; lastActivity: number; spawnedAt: number;
      restartCount: number; restartWindowStart: number } | undefined;
    const adapter: ConversationRuntimeAdapter = {
      id: 'cc', preparesInput: true,
      spawn: vi.fn(async config => (process = { tenantId: config.tenantId, runtime: 'cc', sessionId: SESSION, state: 'ready',
        lastActivity: 1, spawnedAt: 1, restartCount: 0, restartWindowStart: 1 })),
      send: vi.fn(async (_tenant: string, message: StreamJsonMessage, turn?: ConversationTurnContext) => {
        written.push(turn?.prepareInput ? turn.prepareInput(message, { sessionId: SESSION, mode: 'interactive' }) : message);
      }),
      kill: vi.fn(async () => {}), killAll: vi.fn(async () => {}),
      get: vi.fn(() => process), getAll: vi.fn(() => (process ? [process] : [])), getStatus: vi.fn(() => []),
      on: vi.fn((event: string, handler: (...args: unknown[]) => void) => { events.on(event, handler); }) as ConversationRuntimeAdapter['on'],
      emitShutdown: vi.fn(), dispose: vi.fn(),
    };
    const manager = createConversationRuntimeManager();
    manager.register(adapter);
    await manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, sessionId: SESSION });
    for (let i = 0; i < 3; i++) events.emit('response', tenant, { type: 'system', subtype: 'compact_boundary', session_id: SESSION });
    await manager.send(tenant, { type: 'human', content: 'go on' });
    expect(written.map(message => message.content)).toEqual(['go on']);
    vi.unstubAllEnvs();
    rmSync(dir, { recursive: true, force: true });
  });

  async function expectNoOccupancyLine(runtime: 'cc' | 'cc-sdk', mode: 'interactive' | undefined) {
    const dir = mkdtempSync(join(tmpdir(), 'relay-occupancy-other-'));
    vi.stubEnv('PULSE_CONTEXT_COMPACTIONS_PATH', join(dir, 'context', 'context-compactions-v1.json'));
    const events = new EventEmitter();
    const written: StreamJsonMessage[] = [];
    const process = { tenantId: tenant, runtime, sessionId: SESSION, state: 'ready' as const,
      lastActivity: 1, spawnedAt: 1, restartCount: 0, restartWindowStart: 1 };
    const adapter: ConversationRuntimeAdapter = {
      id: runtime, ...(mode ? { preparesInput: true } : {}),
      spawn: vi.fn(async () => process),
      send: vi.fn(async (_tenant: string, message: StreamJsonMessage, turn?: ConversationTurnContext) => {
        written.push(turn?.prepareInput ? turn.prepareInput(message, { sessionId: SESSION, mode }) : message);
      }),
      kill: vi.fn(async () => {}), killAll: vi.fn(async () => {}),
      get: vi.fn(() => process), getAll: vi.fn(() => [process]), getStatus: vi.fn(() => []),
      on: vi.fn((event: string, handler: (...args: unknown[]) => void) => { events.on(event, handler); }) as ConversationRuntimeAdapter['on'],
      emitShutdown: vi.fn(), dispose: vi.fn(),
    };
    const manager = createConversationRuntimeManager();
    manager.register(adapter);
    await manager.spawn({ tenantId: tenant, runtime, workspace: dir, sessionId: SESSION });
    events.emit('context-usage', tenant, { tokens: 900_000, sessionId: SESSION });
    await manager.send(tenant, { type: 'human', content: 'go on' });
    expect(written.map(message => message.content)).toEqual(['go on']);
    vi.unstubAllEnvs();
    rmSync(dir, { recursive: true, force: true });
  }

  it('a cc interactive conversation gets no occupancy line, however much it reports', async () => {
    await expectNoOccupancyLine('cc', 'interactive');
  });

  it('a cc-sdk conversation gets no occupancy line, however much it reports', async () => {
    await expectNoOccupancyLine('cc-sdk', undefined);
  });
});
