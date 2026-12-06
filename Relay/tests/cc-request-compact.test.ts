import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createPool, getSessionJsonlPath } from '../src/pool.js';
import { createConversationRuntimeManager, createPoolConversationAdapter } from '../src/conversation-runtime.js';
import { CC_COMPACT_TOOL, CC_SESSION_WI_TOOL, type CcSessionWiMcp } from '../src/cc-session-wi-mcp.js';
import type { CompactRequestEvent, StreamJsonMessage } from '../src/types.js';
import { COMPACT_CONTINUE_PROMPT, compactContinueTurn, compactTurn } from '../src/cc-compact.js';

// request_compact through the real CC print-mode pool and runtime manager: what CC
// writes to stdout, and what Relay then writes to the same process's stdin.
type MockProcess = EventEmitter & { stdin: PassThrough; stdout: PassThrough; stderr: PassThrough; pid: number;
  stdio: PassThrough[]; kill: ReturnType<typeof vi.fn>; killed: boolean; written: string[] };
let mockSpawn: ReturnType<typeof vi.fn>;
vi.mock('node:child_process', () => ({ spawn: (...args: unknown[]) => mockSpawn(...args) }));

function createMockProcess(): MockProcess {
  const proc = new EventEmitter() as MockProcess;
  proc.stdin = new PassThrough(); proc.stdout = new PassThrough(); proc.stderr = new PassThrough();
  proc.stdio = [proc.stdin, proc.stdout, proc.stderr, new PassThrough(), new PassThrough()];
  proc.pid = 4321; proc.killed = false; proc.written = [];
  proc.stdin.on('data', chunk => proc.written.push(String(chunk)));
  proc.kill = vi.fn(() => { proc.killed = true; proc.emit('exit', 0, 'SIGTERM'); return true; });
  return proc;
}
const tick = () => new Promise(resolve => setTimeout(resolve, 30));
const ticks = async (n = 4) => { for (let i = 0; i < n; i++) await tick(); };
const tenant = 'owner:pulse';
const SESSION = '5f4add7e-4eff-4878-9c67-5c09e94f17f2';
const line = (record: unknown) => `${JSON.stringify(record)}\n`;
const init = (session: string) => line({ type: 'system', subtype: 'init', session_id: session });
const compacted = line({ type: 'system', subtype: 'compact_boundary', compact_metadata: { trigger: 'manual' } });
const result = (session = SESSION) => line({ type: 'result', subtype: 'success', is_error: false, session_id: session });
const failed = line({ type: 'result', subtype: 'error_during_execution', is_error: true, session_id: SESSION });
// CC print mode writes a tool call as its own tool-only assistant record, and its result as a user record.
const call = (id: string, note?: string, extra: Record<string, unknown> = {}, name = CC_COMPACT_TOOL) => line({
  type: 'assistant', session_id: SESSION, ...extra, message: { id: `msg-${id}`, stop_reason: 'tool_use',
    content: [{ type: 'tool_use', id, name, input: note === undefined ? {} : { note } }] } });
const answer = (id: string, extra: Record<string, unknown> = {}, isError = false) => line({ type: 'user', session_id: SESSION,
  ...extra, message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: id, is_error: isError,
    content: [{ type: 'text', text: '已受理' }] }] } });
/** One request_compact call and its clean result on the main thread. */
const request = (id: string, note?: string) => call(id, note) + answer(id);

const server = { type: 'stdio' as const, command: '/reviewed/python',
  args: ['/release/ComputeCost/runtime/codex-mcp-request-purpose.py', '--host', 'cc'] };
const withEntry: CcSessionWiMcp = { server, compactServer: { ...server, args: [...server.args, '--request-compact'] } };

/** The content of every user message written to a process's stdin. */
function inputs(proc: MockProcess): unknown[] {
  return proc.written.join('').split('\n').filter(Boolean).map(raw => JSON.parse(raw).message?.content as unknown);
}
const compactInputs = (proc: MockProcess) => inputs(proc).filter(c => typeof c === 'string' && c.startsWith('/compact'));

describe('request_compact on the CC print-mode pool', () => {
  let dir: string;
  beforeEach(() => {
    mockSpawn = vi.fn();
    dir = mkdtempSync(join(tmpdir(), 'relay-request-compact-'));
    vi.stubEnv('PULSE_CONTEXT_COMPACTIONS_PATH', join(dir, 'context', 'context-compactions-v1.json'));
    vi.stubEnv('PULSE_CC_QUOTA_PATH', join(dir, 'quota', 'cc-quota-v1.json'));
  });
  afterEach(() => { vi.unstubAllEnvs(); rmSync(dir, { recursive: true, force: true }); });

  async function ready(procs: MockProcess[], options: { mcp?: CcSessionWiMcp; guard?: boolean;
    queued?: (tenantId: string, turns: Array<{ message: StreamJsonMessage }>) => void;
    interrupted?: (tenantId: string, payload: { messageText: string }) => void; initSession?: string } = {}) {
    mockSpawn.mockReturnValue(procs[0]);
    for (const next of procs) mockSpawn.mockReturnValueOnce(next);
    const pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print', sessionWiMcp: options.mcp ?? withEntry,
      ...(options.queued ? { onShutdownQueued: options.queued } : {}),
      ...(options.interrupted ? { onShutdownInterrupt: options.interrupted } : {}) });
    const manager = createConversationRuntimeManager();
    manager.register(createPoolConversationAdapter(pool));
    manager.on('error', () => {});
    const spawned = manager.spawn({ tenantId: tenant, runtime: 'cc', workspace: dir, userHome: dir, sessionId: SESSION,
      expectedLastActivity: Date.now(), ...(options.guard ? { sessionWiGuard: true } : {}) });
    procs[0].stdout.write(init(options.initSession ?? SESSION));
    await spawned;
    return { pool, manager };
  }
  /** Turn A is running in `proc`. */
  async function turnA(manager: ReturnType<typeof createConversationRuntimeManager>, content = 'turn A') {
    void manager.send(tenant, { type: 'human', content });
    await tick();
  }
  /** The transcript ends days before the session's last activity: a restart opens a fresh session. */
  function staleTranscript() {
    const jsonl = getSessionJsonlPath(dir, SESSION, dir);
    mkdirSync(dirname(jsonl), { recursive: true });
    writeFileSync(jsonl, line({ type: 'user', uuid: 'u1', timestamp: '2026-01-01T00:00:00.000Z', message: { role: 'user', content: 'hi' } }));
  }

  it('writes /compact and the note into the same process once the requesting turn succeeds', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    const responses: StreamJsonMessage[] = [];
    manager.on('response', (_t, msg) => responses.push(msg));
    await turnA(manager);
    proc.stdout.write(request('toolu_1', '保留 PR 号与下一步'));
    await tick();
    expect(compactInputs(proc)).toEqual([]);
    proc.stdout.write(result());
    await ticks();
    expect(compactInputs(proc)).toEqual(['/compact 保留 PR 号与下一步']);
    proc.stdout.write(compacted + result());
    await ticks();
    // The compact turn is a control turn: its result reaches no channel.
    expect(responses.filter(m => m.type === 'result').at(-1)?.delivery_visibility).toBe('control');
    pool.dispose();
  });

  it('only the prefixed tool called on the main thread, with its own clean result, is a request', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    for (const stream of [
      // Another tool returns the same acknowledgement text.
      call('toolu_a', undefined, {}, CC_SESSION_WI_TOOL) + answer('toolu_a'),
      // A subagent calls it.
      call('toolu_b', 'x', { parent_tool_use_id: 'toolu_agent' }) + answer('toolu_b', { parent_tool_use_id: 'toolu_agent' }),
      // A result for another id, an error result, a call with no result.
      call('toolu_c', 'x') + answer('toolu_other'),
      call('toolu_d', 'x') + answer('toolu_d', {}, true),
      call('toolu_e', 'x'),
      // The same name without the server prefix.
      call('toolu_f', 'x', {}, 'request_compact') + answer('toolu_f'),
    ]) {
      await turnA(manager);
      proc.stdout.write(stream + result());
      await ticks(2);
    }
    expect(compactInputs(proc)).toEqual([]);
    pool.dispose();
  });

  it('an ordinary turn queued ahead runs first, then the compact turn reaches the same process', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await turnA(manager);
    void manager.send(tenant, { type: 'human', content: 'turn B' });
    await tick();
    proc.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    const order = () => inputs(proc).map(c => String(c)).filter(c => c.includes('turn B') || c.startsWith('/compact'));
    expect(order()).toEqual(['turn B']);
    proc.stdout.write(result());
    await ticks();
    expect(order()).toEqual(['turn B', '/compact x']);
    pool.dispose();
  });

  it('a compaction before the queued compact turn is written drops it', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await turnA(manager);
    void manager.send(tenant, { type: 'human', content: 'turn B' });
    await tick();
    proc.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    // Turn B runs first, and CC compacts on its own during it.
    proc.stdout.write(compacted + result());
    await ticks();
    expect(compactInputs(proc)).toEqual([]);
    pool.dispose();
  });

  it('a compaction inside the requesting turn after the request drops it', async () => {
    const warn = vi.spyOn(console, 'warn');
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await turnA(manager);
    proc.stdout.write(request('toolu_1', 'x') + compacted + result());
    await ticks();
    expect(compactInputs(proc)).toEqual([]);
    expect(warn).toHaveBeenCalledWith(expect.objectContaining({
      tenant, session: SESSION, msg: 'request_compact dropped', reason: 'compacted_since' }));
    warn.mockRestore();
    pool.dispose();
  });

  for (const after of ['another session', 'no process']) it(`a compact turn held at the barrier while the conversation moves to ${after} is logged for the session that asked`, async () => {
    const warn = vi.spyOn(console, 'warn');
    const first = createMockProcess(), second = createMockProcess();
    mockSpawn.mockReturnValueOnce(first).mockReturnValueOnce(second);
    const pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print', sessionWiMcp: withEntry });
    // The maintenance barrier holds every turn until it opens.
    let open!: () => void;
    const gate = new Promise<'admitted'>(resolve => { open = () => resolve('admitted'); });
    let holding = false;
    const manager = createConversationRuntimeManager({ barrier: { admit: async () => (holding ? gate : 'admitted') as never } });
    manager.register(createPoolConversationAdapter(pool));
    manager.on('error', () => {});
    const config = { tenantId: tenant, workspace: dir, userHome: dir, expectedLastActivity: Date.now() };
    const spawned = manager.spawn({ ...config, runtime: 'cc', sessionId: SESSION });
    first.stdout.write(init(SESSION));
    await spawned;
    await turnA(manager);
    // Session A confirms a request; its compact turn waits at the barrier.
    holding = true;
    first.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    await pool.kill(tenant);
    const OTHER = '0b9f4c1e-2a43-4f7e-9d55-3a1c7e6b8d20';
    if (after === 'another session') {
      const respawned = pool.spawn({ ...config, sessionId: OTHER });
      second.stdout.write(init(OTHER));
      await respawned;
    }
    open();
    await ticks();
    expect([...compactInputs(first), ...compactInputs(second)]).toEqual([]);
    expect(warn).toHaveBeenCalledWith(expect.objectContaining({
      tenant, session: SESSION, msg: 'request_compact dropped', reason: 'session_or_process_changed' }));
    warn.mockRestore();
    pool.dispose();
  });

  it('a compact turn recorded before it carried its session is logged for the session its fence names', async () => {
    const warn = vi.spyOn(console, 'warn');
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    const ASKED = '7d2e1c90-5b4a-4c3e-8f21-6a0b9d3e4f15';
    // The earlier record: the compact field holds only the compaction count; the session is in the fence.
    const legacy = JSON.parse(JSON.stringify(compactTurn({ note: 'x', sessionId: ASKED, instance: 'proc-1', boundaries: 0 })));
    legacy.relay_compact_turn = { boundaries: 0 };
    await manager.send(tenant, legacy);
    await ticks(2);
    expect(compactInputs(proc)).toEqual([]);
    expect(warn).toHaveBeenCalledWith(expect.objectContaining({
      tenant, session: ASKED, msg: 'request_compact dropped', reason: 'session_or_process_changed' }));
    warn.mockRestore();
    pool.dispose();
  });

  it('a compact turn the manager refuses for another process is logged as dropped', async () => {
    const warn = vi.spyOn(console, 'warn');
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await manager.send(tenant, compactTurn({ note: 'x', sessionId: SESSION, instance: 'an-earlier-process', boundaries: 0 }));
    await ticks(2);
    expect(compactInputs(proc)).toEqual([]);
    expect(warn).toHaveBeenCalledWith(expect.objectContaining({
      tenant, session: SESSION, msg: 'request_compact dropped', reason: 'session_or_process_changed' }));
    warn.mockRestore();
    pool.dispose();
  });

  it('a requesting turn that fails honours nothing', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await turnA(manager);
    proc.stdout.write(request('toolu_1', 'x') + failed);
    await ticks();
    expect(compactInputs(proc)).toEqual([]);
    pool.dispose();
  });

  it('a requesting turn interrupted by a crash honours nothing in the restarted process', async () => {
    const first = createMockProcess();
    const second = createMockProcess();
    const { pool, manager } = await ready([first, second]);
    await turnA(manager);
    first.stdout.write(request('toolu_1', 'x'));
    await tick();
    first.emit('exit', 1, null);
    await ticks();
    // Turn A is replayed; its replay ends with a plain success.
    expect(inputs(second).map(String)).toContain('turn A');
    second.stdout.write(result());
    await ticks();
    expect([...compactInputs(first), ...compactInputs(second)]).toEqual([]);
    pool.dispose();
  });

  it('after a leak nudge, a late request of the abandoned turn and its late success honour nothing; the turn after honours again', async () => {
    vi.stubEnv('RELAY_ENABLE_PRINT_LEAK_GUARD', 'true');
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await turnA(manager);
    proc.written.length = 0;
    proc.stdout.write(line({ type: 'assistant', session_id: SESSION, message: { id: 'leak-0', stop_reason: 'end_turn',
      content: [{ type: 'text', text: '<invoke name="Bash"><parameter name="command">ls</parameter></invoke>' }] } }));
    await tick();
    // The nudge is already on stdin when the abandoned turn's late request and success arrive.
    expect(proc.written.join('')).toContain('[Relay] 你上一条');
    proc.stdout.write(request('toolu_late', 'late') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual([]);
    // The nudge's own turn ends: still nothing.
    proc.stdout.write(request('toolu_nudge', 'nudge') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual([]);
    await turnA(manager, 'turn B');
    proc.stdout.write(request('toolu_b', 'after') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual(['/compact after']);
    pool.dispose();
  });

  it('two requests in one turn write the later note, once', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await turnA(manager);
    proc.stdout.write(request('toolu_1', 'first') + request('toolu_2', 'second') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual(['/compact second']);
    pool.dispose();
  });

  it('a compact turn in flight when CC crashes is not replayed into a fresh session', async () => {
    const first = createMockProcess();
    const second = createMockProcess();
    const { pool, manager } = await ready([first, second]);
    await turnA(manager);
    first.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    expect(compactInputs(first)).toEqual(['/compact x']);
    staleTranscript();
    first.emit('exit', 1, null);
    await ticks();
    const args = mockSpawn.mock.calls[1][1] as string[];
    expect(args[args.indexOf('--session-id') + 1]).not.toBe(SESSION);
    expect(compactInputs(second)).toEqual([]);
    pool.dispose();
  });

  it('a compact turn in flight when CC crashes is not replayed into the same session resumed in a new process', async () => {
    const first = createMockProcess();
    const second = createMockProcess();
    const { pool, manager } = await ready([first, second]);
    await turnA(manager);
    first.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    expect(compactInputs(first)).toEqual(['/compact x']);
    first.emit('exit', 1, null);
    await ticks();
    const args = mockSpawn.mock.calls[1][1] as string[];
    expect(args.includes('--resume') ? args[args.indexOf('--resume') + 1] : args[args.indexOf('--session-id') + 1]).toBe(SESSION);
    expect(compactInputs(second)).toEqual([]);
    // The refusal closes the lost turn: the next human turn reaches the new process.
    void manager.send(tenant, { type: 'human', content: 'turn C' });
    await ticks();
    expect(inputs(second).map(String)).toContain('turn C');
    pool.dispose();
  });

  it('every replay of a lost turn is written through doSend, where the fence is checked', () => {
    const source = readFileSync(join(__dirname, '..', 'src', 'pool.ts'), 'utf8');
    const replays = source.match(/[\w.]+\([^()]*\{ ?isReplay: ?true ?\}\)/g) ?? [];
    expect(replays).toHaveLength(8);
    expect(replays.every(call => call.startsWith('doSend('))).toBe(true);
    // One write of a turn to CC stdin, inside doSend.
    expect(source.match(/writeMessage\(proc\.process\.stdin!/g)).toHaveLength(1);
  });

  it('a compact turn waiting behind a turn that ends in a switch or rollover respawn is not written to the new process', async () => {
    // The pool alone, as a switch or rollover drives it: kill, then spawn the conversation again.
    const first = createMockProcess();
    const second = createMockProcess();
    mockSpawn.mockReturnValueOnce(first).mockReturnValueOnce(second);
    const pool = createPool({ cleanupIntervalMs: 999999, ccMode: 'print', sessionWiMcp: withEntry });
    pool.on('error', () => {});
    const requests: CompactRequestEvent[] = [];
    pool.on('compact-request', (_t, request) => requests.push(request));
    const config = { tenantId: tenant, workspace: dir, userHome: dir, sessionId: SESSION, expectedLastActivity: Date.now() };
    let spawned = pool.spawn(config);
    first.stdout.write(init(SESSION));
    await spawned;
    await pool.send(tenant, { type: 'human', content: 'turn A' });
    void pool.send(tenant, { type: 'human', content: 'turn B' }).catch(() => {});
    first.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    expect(requests).toHaveLength(1);
    // Turn B runs; the compact turn waits behind it, and B's switch kills and respawns the conversation.
    const turn = compactTurn(requests[0]);
    void pool.send(tenant, turn).catch(() => {});
    await tick();
    expect(compactInputs(first)).toEqual([]);
    await pool.kill(tenant);
    spawned = pool.spawn(config);
    second.stdout.write(init(SESSION));
    await spawned;
    // Delivered again after the respawn, as a recorded turn is: refused, and the process takes the next turn.
    await pool.send(tenant, JSON.parse(JSON.stringify(turn)));
    await pool.send(tenant, { type: 'human', content: 'turn C' });
    await tick();
    expect(compactInputs(second)).toEqual([]);
    expect(inputs(second).map(String)).toContain('turn C');
    pool.dispose();
  });

  it('a compact turn recorded at Relay shutdown is not written after the restart', async () => {
    const proc = createMockProcess();
    const recorded: StreamJsonMessage[] = [];
    const { pool, manager } = await ready([proc], { queued: (_t, turns) => recorded.push(...turns.map(t => t.message)),
      interrupted: () => {} });
    await turnA(manager);
    void manager.send(tenant, { type: 'human', content: 'turn B' });
    await tick();
    proc.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    // Turn B runs; the compact turn waits behind it when Relay shuts down, and is recorded.
    manager.emitShutdown();
    const persisted = recorded.filter(m => String(m.content).startsWith('/compact')).map(m => JSON.parse(JSON.stringify(m)));
    expect(persisted).toHaveLength(1);
    pool.dispose();

    // Restart: a new pool resumes the same session, and the record is delivered again.
    const next = createMockProcess();
    const restarted = await ready([next]);
    void restarted.manager.send(tenant, persisted[0]);
    await ticks();
    expect(compactInputs(next)).toEqual([]);
    restarted.pool.dispose();
  });

  it('with only a compact turn in flight, Relay shutdown records no user interruption and keeps a queued human message', async () => {
    const proc = createMockProcess();
    const interrupted: string[] = [];
    const recorded: StreamJsonMessage[] = [];
    const ends: unknown[] = [];
    const { pool, manager } = await ready([proc], { queued: (_t, turns) => recorded.push(...turns.map(t => t.message)),
      interrupted: (_t, payload) => interrupted.push(payload.messageText) });
    pool.on('session-end', (_t, reason) => ends.push(reason));
    await turnA(manager);
    proc.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual(['/compact x']);
    // A human message arrives while the compact turn runs, and waits.
    void manager.send(tenant, { type: 'human', content: 'turn C' });
    await tick();
    manager.emitShutdown();
    // Turn A ended with its own result: nobody waits on the compact turn.
    expect(interrupted).toEqual([]);
    expect(ends).toEqual([{ type: 'relay-shutdown', wasBusy: false }]);
    expect(recorded.map(m => m.content)).toEqual(['turn C']);
    pool.dispose();
  });

  it('a SIGTERM exit with only a compact turn in flight records no user interruption', async () => {
    const proc = createMockProcess();
    const interrupted: string[] = [];
    const ends: unknown[] = [];
    const { pool, manager } = await ready([proc], { queued: () => {},
      interrupted: (_t, payload) => interrupted.push(payload.messageText) });
    pool.on('session-end', (_t, reason) => ends.push(reason));
    await turnA(manager);
    proc.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual(['/compact x']);
    proc.emit('exit', 143, null);
    await tick();
    expect(interrupted).toEqual([]);
    expect(ends).toEqual([{ type: 'relay-shutdown', wasBusy: false }]);
    pool.dispose();
  });

  it('a human turn in flight at Relay shutdown is still recorded as interrupted', async () => {
    const proc = createMockProcess();
    const interrupted: string[] = [];
    const { pool, manager } = await ready([proc], { queued: () => {},
      interrupted: (_t, payload) => interrupted.push(payload.messageText) });
    await turnA(manager);
    manager.emitShutdown();
    expect(interrupted.length).toBeGreaterThan(0);
    expect(new Set(interrupted)).toEqual(new Set(['turn A']));
    pool.dispose();
  });

  it('init naming another session than the one spawned drops the request', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc], { initSession: 'aaaaaaaa-1111-2222-3333-444444444444' });
    await turnA(manager);
    proc.stdout.write(request('toolu_1', 'x') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual([]);
    pool.dispose();
  });

  it('the note reaches stdin byte for byte, without reminder, hint or annotation, under sessionWiGuard', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc], { guard: true });
    // Occupancy past 30 万 is committed, so ordinary turns carry the occupancy line.
    await turnA(manager);
    proc.stdout.write(line({ type: 'assistant', session_id: SESSION, message: { id: 'm', content: [{ type: 'text', text: 'ok' }],
      usage: { input_tokens: 5, cache_creation_input_tokens: 5, cache_read_input_tokens: 400_000 } } }) + result());
    await ticks();
    proc.written.length = 0;
    await turnA(manager, 'turn B');
    expect(proc.written.join('')).toContain('[Relay] 上下文已用 40 万');
    const note = '保留：PR #1941、#1942；下一步 `tsc` 与 vitest <env -i> "引号" \\ 反斜杠';
    proc.stdout.write(request('toolu_1', note) + result());
    await ticks();
    const written = proc.written.join('').split('\n').filter(Boolean).map(raw => JSON.parse(raw));
    const sent = written.filter(m => typeof m.message?.content === 'string' && m.message.content.startsWith('/compact'));
    expect(sent).toHaveLength(1);
    expect(sent[0].message.content).toBe(`/compact ${note}`);
    expect(sent[0]).toEqual({ type: 'user', message: { role: 'user', content: `/compact ${note}` }, parent_tool_use_id: null, session_id: null });
    pool.dispose();
  });

  it('an empty note sends /compact alone', async () => {
    const proc = createMockProcess();
    const { pool, manager } = await ready([proc]);
    await turnA(manager);
    proc.stdout.write(request('toolu_1') + result());
    await ticks();
    expect(compactInputs(proc)).toEqual(['/compact']);
    pool.dispose();
  });

  it('the occupancy line names request_compact only in a process that registered it', async () => {
    const occupied = line({ type: 'assistant', session_id: SESSION, message: { id: 'm', content: [{ type: 'text', text: 'ok' }],
      usage: { input_tokens: 5, cache_creation_input_tokens: 5, cache_read_input_tokens: 400_000 } } });
    for (const [mcp, named] of [[withEntry, true], [{ server }, false]] as const) {
      const proc = createMockProcess();
      const { pool, manager } = await ready([proc], { mcp });
      await turnA(manager);
      proc.stdout.write(occupied + result());
      await ticks();
      proc.written.length = 0;
      await turnA(manager, 'turn B');
      const written = proc.written.join('');
      expect(written).toContain('[Relay] 上下文已用 40 万 token（过 30 万）。');
      expect(written.includes('request_compact')).toBe(named);
      pool.dispose();
    }
  });

  describe('the continuation turn after a requested compaction', () => {
    const continued = (proc: MockProcess) => inputs(proc).filter(c => typeof c === 'string' && c.includes(COMPACT_CONTINUE_PROMPT));
    const reply = (text: string) => line({ type: 'assistant', session_id: SESSION,
      message: { id: `msg-${text}`, stop_reason: 'end_turn', content: [{ type: 'text', text }] } });
    /** Turn A asks for a compaction; its compact turn is written to `proc`. */
    async function compactTurnRunning(proc: MockProcess, manager: ReturnType<typeof createConversationRuntimeManager>) {
      await turnA(manager);
      proc.stdout.write(request('toolu_1', '保留 WI 与下一步') + result());
      await ticks();
      expect(compactInputs(proc)).toEqual(['/compact 保留 WI 与下一步']);
    }

    it('with nothing queued, a compaction the Agent asked for is followed by one visible continuation turn in the same process', async () => {
      const proc = createMockProcess();
      const { pool, manager } = await ready([proc]);
      const responses: StreamJsonMessage[] = [];
      manager.on('response', (_t, msg) => responses.push(msg));
      await compactTurnRunning(proc, manager);
      expect(continued(proc)).toEqual([]);
      proc.stdout.write(compacted + result());
      await ticks();
      expect(continued(proc)).toEqual([COMPACT_CONTINUE_PROMPT]);
      // Its reply reaches the channel as any turn's does.
      responses.length = 0;
      proc.stdout.write(reply('继续推进') + result());
      await ticks();
      const delivered = responses.filter(m => m.type === 'assistant' || m.type === 'result');
      expect(delivered.map(m => m.type)).toEqual(['assistant', 'result']);
      expect(delivered.every(m => m.delivery_visibility !== 'control')).toBe(true);
      // One continuation per compaction.
      expect(continued(proc)).toHaveLength(1);
      pool.dispose();
    });

    it('a continuation turn that asks for another compaction gets it, and one continuation after it', async () => {
      const proc = createMockProcess();
      const { pool, manager } = await ready([proc]);
      await compactTurnRunning(proc, manager);
      proc.stdout.write(compacted + result());
      await ticks();
      proc.stdout.write(request('toolu_2', '再压一次') + result());
      await ticks();
      expect(compactInputs(proc)).toEqual(['/compact 保留 WI 与下一步', '/compact 再压一次']);
      proc.stdout.write(compacted + result());
      await ticks();
      expect(continued(proc)).toHaveLength(2);
      proc.stdout.write(result());
      await ticks();
      expect(continued(proc)).toHaveLength(2);
      pool.dispose();
    });

    it('a human turn queued behind the compact turn goes on instead: no continuation is added', async () => {
      const proc = createMockProcess();
      const { pool, manager } = await ready([proc]);
      await compactTurnRunning(proc, manager);
      const sentB = manager.send(tenant, { type: 'human', content: 'turn B' });
      await tick();
      proc.stdout.write(compacted + result());
      await sentB;
      expect(inputs(proc).some(c => String(c).includes('turn B'))).toBe(true);
      proc.stdout.write(result());
      await ticks();
      expect(continued(proc)).toEqual([]);
      pool.dispose();
    });

    for (const [ending, stream] of [['fails', compacted + failed], ['ends without compacting', result()],
      ['reports another session', compacted + result('9a8b7c6d-0000-4000-8000-000000000001')]] as const)
      it(`a compact turn that ${ending} is not followed by a continuation`, async () => {
        const proc = createMockProcess();
        const { pool, manager } = await ready([proc]);
        await compactTurnRunning(proc, manager);
        proc.stdout.write(stream);
        await ticks();
        expect(continued(proc)).toEqual([]);
        pool.dispose();
      });

    it('a compact turn refused because CC compacted before it was written is not followed by a continuation', async () => {
      const proc = createMockProcess();
      const { pool, manager } = await ready([proc]);
      await turnA(manager);
      const sentB = manager.send(tenant, { type: 'human', content: 'turn B' });
      await tick();
      proc.stdout.write(request('toolu_1', 'x') + result());
      await sentB;
      // Turn B runs first, and CC compacts on its own during it: the compact turn is refused.
      proc.stdout.write(compacted + result());
      await ticks();
      expect(compactInputs(proc)).toEqual([]);
      expect(continued(proc)).toEqual([]);
      pool.dispose();
    });

    it('a human /compact is not followed by a continuation', async () => {
      const proc = createMockProcess();
      const { pool, manager } = await ready([proc]);
      await manager.send(tenant, { type: 'human', content: '/compact 人类要的摘要' });
      expect(compactInputs(proc)).toEqual(['/compact 人类要的摘要']);
      proc.stdout.write(compacted + result());
      await ticks();
      expect(continued(proc)).toEqual([]);
      pool.dispose();
    });

    for (const path of ['Relay shutdown', 'shutdown custody', 'a SIGTERM exit'] as const)
      it(`with the continuation turn in flight, ${path} records no user interruption and keeps a queued human message`, async () => {
        const proc = createMockProcess();
        const interrupted: string[] = [];
        const recorded: unknown[] = [];
        const ends: unknown[] = [];
        const { pool, manager } = await ready([proc], { queued: (_t, turns) => recorded.push(...turns.map(t => t.message.content)),
          interrupted: (_t, payload) => interrupted.push(payload.messageText) });
        pool.on('session-end', (_t, reason) => ends.push(reason));
        await compactTurnRunning(proc, manager);
        proc.stdout.write(compacted + result());
        await ticks();
        expect(continued(proc)).toEqual([COMPACT_CONTINUE_PROMPT]);
        // A human message arrives while the continuation runs, and waits.
        const sentC = manager.send(tenant, { type: 'human', content: 'turn C' });
        await tick();
        if (path === 'Relay shutdown') {
          manager.emitShutdown();
        } else if (path === 'shutdown custody') {
          const batch = pool.prepareCustody!(tenant, 'resume')[0]!;
          expect(batch.interruption).toBeUndefined();
          batch.confirm();
          batch.commit('durable-pending');
        } else {
          proc.emit('exit', 143, null);
        }
        // Turn C is recorded for the resume path, and its send ends without an error.
        await expect(sentC).resolves.toBeUndefined();
        expect(recorded).toEqual(['turn C']);
        if (path !== 'shutdown custody') expect(ends).toEqual([{ type: 'relay-shutdown', wasBusy: false }]);
        expect(interrupted).toEqual([]);
        pool.dispose();
      });

    it('with the continuation turn in flight, a SIGTERM whose record fails keeps turn C for the shutdown custody, which settles it', async () => {
      const proc = createMockProcess();
      const recorded: unknown[] = [];
      let writes = 0;
      const { pool, manager } = await ready([proc], { interrupted: () => {}, queued: (_t, turns) => {
        if (++writes === 1) throw new Error('ENOSPC: no space left on device');
        recorded.push(...turns.map(t => t.message.content));
      } });
      await compactTurnRunning(proc, manager);
      proc.stdout.write(compacted + result());
      await ticks();
      expect(continued(proc)).toEqual([COMPACT_CONTINUE_PROMPT]);
      let settled = false;
      const sentC = manager.send(tenant, { type: 'human', content: 'turn C' });
      void sentC.then(() => { settled = true; });
      await tick();
      const warn = vi.spyOn(console, 'warn');
      expect(() => proc.emit('exit', 143, null)).not.toThrow();
      warn.mockRestore();
      await tick();
      expect(recorded).toEqual([]);
      expect(settled).toBe(false);
      // The custody takes turn C over, records it on the second write, and its send ends cleanly.
      const batch = pool.prepareCustody!(tenant, 'resume')[0]!;
      expect(batch.interruption).toBeUndefined();
      batch.confirm();
      batch.commit('durable-pending');
      await expect(sentC).resolves.toBeUndefined();
      expect(recorded).toEqual(['turn C']);
      pool.dispose();
    });

    it('a continuation turn the manager refuses for another process is logged with its tenant, session and reason', async () => {
      const warn = vi.spyOn(console, 'warn');
      const proc = createMockProcess();
      const { pool, manager } = await ready([proc]);
      await manager.send(tenant, compactContinueTurn({ sessionId: SESSION, instance: 'an-earlier-process' }));
      await ticks(2);
      expect(continued(proc)).toEqual([]);
      expect(warn).toHaveBeenCalledWith(expect.objectContaining({
        tenant, session: SESSION, msg: 'compact continuation dropped', reason: 'session_or_process_changed' }));
      warn.mockRestore();
      pool.dispose();
    });
  });
});
