import { describe, expect, it, vi } from 'vitest';
import { createMaintenanceBarrier } from '../src/maintenance-barrier.js';
import { createConversationRuntimeManager, type ConversationProcess, type ConversationRuntimeAdapter } from '../src/conversation-runtime.js';
import { persistQueuedTurns, replayPendingTurns, unrecordPendingTurn } from '../src/shutdown-interrupts.js';
import type { PersistedSession, RecoveryTicket } from '../src/types.js';

function deferred<T = void>() {
  let resolve!: (value: T | PromiseLike<T>) => void, reject!: (reason: unknown) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}
async function fixture() {
  const sessions: Record<string, PersistedSession> = {};
  for (const key of ['a', 'b', 'c']) sessions[key] = { poolKey: key, agentId: key, sessionId: key, status: 'active', lastActivity: 1, turnCount: 0, maxTurns: 100 };
  const state = { getSession: (key: string) => sessions[key], getAllSessions: () => sessions,
    updateSession: (key: string, patch: Partial<PersistedSession>) => { Object.assign(sessions[key], patch); }, flush: vi.fn() };
  const record = vi.fn(turn => { persistQueuedTurns(state, [turn], Date.now()); return true; });
  const unrecord = vi.fn(turn => unrecordPendingTurn(state, turn.tenantId, turn.seq));
  const barrier = createMaintenanceBarrier(Date.now, { recordTurn: record, unrecordTurn: unrecord });
  const sent: string[] = [], processes = new Map<string, ConversationProcess>();
  const adapter = { id: 'cc', spawn: vi.fn(async config => {
    const proc = { tenantId: config.tenantId, runtime: 'cc', sessionId: config.sessionId, state: 'ready',
      lastActivity: 1, spawnedAt: 1, restartCount: 0, restartWindowStart: 1 } as ConversationProcess;
    processes.set(config.tenantId, proc); return proc;
  }), send: vi.fn(async (key, message) => { sent.push(`${key}:${message.content}`); }),
    get: (key: string) => processes.get(key), getAll: () => [...processes.values()], getStatus: () => [],
    kill: vi.fn(async (key: string) => { processes.delete(key); }), killAll: vi.fn(async () => {}), on: vi.fn(),
    // This fake holds no runtime FIFO; the real journal/pending fixtures own recovery records.
    prepareCustody: () => [], custodyKeys: () => [], releaseCustody: () => {},
    emitShutdown: () => new Set<string>(), dispose: vi.fn(),
  } as unknown as ConversationRuntimeAdapter;
  const runtime = createConversationRuntimeManager({ barrier }); runtime.register(adapter);
  for (const tenantId of ['a', 'b', 'c']) await runtime.spawn({ tenantId, runtime: 'cc', workspace: '/tmp/w', sessionId: tenantId });
  return { barrier, runtime, adapter, processes, sent, record, unrecord, state, sessions };
}
function register(f: Awaited<ReturnType<typeof fixture>>, operations: Array<[string, (ticket: RecoveryTicket) => Promise<unknown>]>) {
  const start = f.barrier.startupResumeByKey();
  const attempts: Promise<void>[] = [];
  start(run => { for (const [key, operation] of operations) { const attempt = run(key, operation); attempt.catch(() => {}); attempts.push(attempt); } });
  return attempts;
}

describe('canonical conversation recovery', () => {
  it('does not retain a completed recovery submission permit for ordinary turn fallback', async () => {
    const f = await fixture(), replacement = new Map<string, ConversationProcess>();
    const codex = { ...f.adapter, id: 'codex', on: vi.fn(),
      spawn: vi.fn(async config => {
        if (config.recoveryTicket && !config.recoveryTicket.canSubmit()) throw new Error('expired recovery permit');
        const proc = { ...f.processes.get(config.tenantId)!, tenantId: config.tenantId, runtime: 'codex', sessionId: config.sessionId } as ConversationProcess;
        replacement.set(config.tenantId, proc); return proc;
      }), get: (key: string) => replacement.get(key), getAll: () => [...replacement.values()], send: vi.fn(async () => {}),
    } as ConversationRuntimeAdapter;
    f.runtime.register(codex);
    let ticket!: RecoveryTicket;
    await Promise.all(register(f, [['a', async current => {
      ticket = current;
      await f.runtime.spawn({ tenantId: 'a', conversationRuntimePreference: ['cc', 'codex'], workspace: '/tmp/w', sessionId: 'recovered', recoveryTicket: current });
    }]]));
    expect(ticket.canSubmit()).toBe(false);
    await f.runtime.send('a', { type: 'human', content: 'ordinary after recovery' });
    const errorHandler = vi.mocked(f.adapter.on).mock.calls.find(([name]) => name === 'error')![1] as (key: string, error: Error) => void;
    errorHandler('a', new Error('429 runtime unavailable'));
    await vi.waitFor(() => expect(codex.send).toHaveBeenCalledOnce());
    const config = vi.mocked(codex.spawn).mock.calls[0][0];
    expect(config.recoveryTicket).toBeUndefined(); expect(config.adoptionFence?.isCurrent()).toBe(true);
    expect(f.runtime.get('a')?.runtime).toBe('codex'); f.runtime.dispose();
  });

  it('registers atomically before intake and isolates a hung key from other agents', async () => {
    const f = await fixture(), stalled = deferred();
    const start = f.barrier.startupResumeByKey();
    const nextA = f.runtime.send('a', { type: 'human', content: 'new' });
    const nextB = f.runtime.send('b', { type: 'human', content: 'new' });
    await Promise.resolve(); expect(f.sent).toEqual([]);
    let a!: Promise<void>, b!: Promise<void>;
    start(run => {
      a = run('a', async () => stalled.promise); a.catch(() => {});
      b = run('b', ticket => f.runtime.send('b', { type: 'human', content: 'old' }, { resume: true, recovery: ticket }));
    });
    await b; await nextB;
    expect(f.sent).toEqual(['b:old', 'b:new']);
    const control = f.runtime.beginRecoveryControl('a');
    await expect(a).rejects.toThrow('recovery_cancelled');
    await control.finish('ready'); await nextA;
    expect(f.sent).toContain('a:new'); f.runtime.dispose();
  });

  it('blocks the affected key after partial discovery fails and leaves unrelated keys usable', async () => {
    const f = await fixture(), start = f.barrier.startupResumeByKey();
    const phase = vi.fn(async () => {}), next = f.runtime.send('b', { type: 'human', content: 'new' });
    const affected = f.runtime.send('a', { type: 'human', content: 'affected' });
    let abandoned!: Promise<void>;
    expect(() => start(run => { abandoned = run('a', phase); throw new Error('discovery failed'); })).not.toThrow();
    await expect(abandoned).rejects.toThrow('discovery failed');
    await next;
    expect(phase).not.toHaveBeenCalled(); expect(f.sent).toEqual(['b:new']);
    expect(f.barrier.status().recovery).toEqual({ discovering: false, conversations: [{ tenantId: 'a', state: 'blocked' }] });
    let retried!: Promise<void>; start(run => { retried = run('a', phase); });
    await retried; await affected; expect(phase).toHaveBeenCalledOnce(); expect(f.sent).toEqual(['b:new', 'a:affected']); f.runtime.dispose();
  });

  it('isolates a registration owner conflict from other registered keys', async () => {
    const f = await fixture(), owner = { isCurrent: () => true }, conflict = { isCurrent: () => true };
    f.runtime.registerRecovery('a', async () => {}, owner);
    await f.runtime.runRecovery('a');
    const start = f.barrier.startupResumeByKey();
    let rejected!: Promise<void>, recovered!: Promise<void>;
    const affected = f.runtime.send('a', { type: 'human', content: 'affected' });
    const next = f.runtime.send('b', { type: 'human', content: 'next' });
    expect(() => start(run => {
      rejected = run('a', async () => {}, conflict);
      recovered = run('b', async () => {});
    })).not.toThrow();
    await expect(rejected).rejects.toThrow('recovery_owner_conflict'); await recovered; await next;
    expect(f.sent).toEqual(['b:next']);
    expect(f.barrier.status().recovery).toEqual({ discovering: false, conversations: [{ tenantId: 'a', state: 'blocked' }] });
    // Retry uses the original owner's complete canonical, never the conflicting one.
    await f.runtime.retryRecovery('a'); await affected; f.runtime.dispose();
  });

  it('does not let work cancelled by a registration conflict reopen its key on late completion', async () => {
    const f = await fixture(), old = deferred(), owner = { isCurrent: () => true };
    let ticket!:RecoveryTicket, first!:Promise<void>;
    f.barrier.startupResumeByKey()(run=>{first=run('a',async current=>{ticket=current;await old.promise;},owner);});
    first.catch(()=>{});
    await vi.waitFor(()=>expect(ticket).toBeDefined());
    let rejected!:Promise<void>, recovered!:Promise<void>;
    f.barrier.startupResumeByKey()(run=>{
      rejected=run('a',async()=>{}, {isCurrent:()=>true});
      recovered=run('b',async()=>{});
    });
    await expect(rejected).rejects.toThrow('recovery_owner_conflict');
    await expect(first).rejects.toThrow('recovery_registration_failed'); await recovered;
    expect(ticket.isCurrent()).toBe(true); expect(ticket.canSubmit()).toBe(false);
    old.resolve(); await Promise.resolve(); await Promise.resolve();
    expect(f.barrier.status().recovery?.conversations).toEqual([{tenantId:'a',state:'blocked'}]);
    await f.runtime.send('b',{type:'human',content:'unaffected'}); expect(f.sent).toEqual(['b:unaffected']);
    f.runtime.dispose();
  });

  it.each(['now', 'deferred'] as const)('contains a %s discovery exception without an uncaught startup callback', async mode => {
    const f = await fixture(), start = f.barrier.startupResumeByKey();
    const hold = mode === 'deferred' ? f.barrier.hold(60_000) : undefined;
    let rejected!: Promise<void>;
    expect(start(run => { rejected = run('a', async () => {}); throw new Error('callback failed'); })).toBe(mode);
    if (hold?.ok) expect(() => f.barrier.release(hold.token)).not.toThrow();
    await expect(rejected).rejects.toThrow('callback failed');
    await f.runtime.send('b', { type: 'human', content: 'usable' });
    expect(f.sent).toEqual(['b:usable']); expect(f.barrier.status().recovery?.discovering).toBe(false);
    f.runtime.dispose();
  });

  it('retries the complete ordered canonical plan without a last-operation shortcut', async () => {
    const f = await fixture(); let healthy = false;
    const first = vi.fn(async () => { if (!healthy) throw new Error('first failed'); });
    const last = vi.fn(async () => {});
    await Promise.allSettled(register(f, [['a', first], ['a', last]]));
    const next = f.runtime.send('a', { type: 'human', content: 'new' });
    await expect(f.runtime.retryRecovery('a')).rejects.toThrow('first failed');
    expect(first).toHaveBeenCalledTimes(2); expect(last).not.toHaveBeenCalled(); expect(f.sent).toEqual([]);
    healthy = true; await f.runtime.runRecovery('a'); await next;
    expect(first).toHaveBeenCalledTimes(3); expect(last).toHaveBeenCalledOnce(); f.runtime.dispose();
  });

  it('closes successful attempt submission rights while preserving the admitted turn epoch', async () => {
    const f = await fixture(); let ticket!: RecoveryTicket;
    await Promise.all(register(f, [['a', async current => { ticket = current; }]]));
    expect(ticket.isCurrent()).toBe(true); expect(ticket.canSubmit()).toBe(false);
    await expect(f.runtime.send('a', { type: 'human', content: 'late new recovery' }, { resume: true, recovery: ticket })).rejects.toThrow('recovery_cancelled');
    expect(f.sent).toEqual([]); f.runtime.dispose();
  });

  it('does not abort an already admitted turn when a normal failed recovery retries', async () => {
    const f = await fixture(); let ticket!: RecoveryTicket, calls = 0;
    const [attempt] = register(f, [['a', async current => {
      if (++calls === 1) {
        ticket = current;
        await f.runtime.send('a', { type: 'human', content: 'admitted old' }, { resume: true, recovery: current });
        throw new Error('later phase failed');
      }
    }]]);
    await expect(attempt).rejects.toThrow('later phase failed');
    await f.runtime.retryRecovery('a');
    expect(ticket.isCurrent()).toBe(true); expect(ticket.canSubmit()).toBe(false);
    expect(f.sent).toEqual(['a:admitted old']); f.runtime.dispose();
  });

  it('retains old sequence 50 until its actual runtime receipt, then replays 51 before new intake', async () => {
    const f = await fixture(), start = f.barrier.startupResumeByKey();
    const original = f.runtime.send('a', { type: 'human', content: '50' }, { seq: 50 });
    await vi.waitFor(() => expect(f.record).toHaveBeenCalledOnce());
    f.sessions.a.pendingMaintenanceTurns!.push({ seq: 51, queuedAt: Date.now(), message: { type: 'human', content: '51' } });
    const next = f.runtime.send('a', { type: 'human', content: 'new' }, { seq: 52 });
    let recovered!: Promise<void>, done = false;
    let held!: Extract<ReturnType<typeof f.barrier.hold>, { ok: true }>;
    start(run => {
      recovered = run('a', ticket => replayPendingTurns(f.state, 'a', (message, options) => f.runtime.send('a', message, { ...options, recovery: ticket })));
      recovered.then(() => { done = true; });
      const result = f.barrier.hold(60_000); if (!result.ok) throw new Error('hold failed'); held = result;
    });
    await Promise.resolve(); await Promise.resolve(); expect(done).toBe(false); expect(f.sent).toEqual([]);
    f.barrier.release(held.token); await recovered; await original; await next;
    expect(f.sent).toEqual(['a:50', 'a:51', 'a:new']);
    expect(f.sessions.a.pendingMaintenanceTurns).toEqual([]); f.runtime.dispose();
  });

  it('joins a dispatched original copy until actual receipt rather than sending a duplicate', async () => {
    const f = await fixture(), start = f.barrier.startupResumeByKey();
    const admitted = deferred(); let receipt!: () => void;
    (f.adapter as { admitsTurns: boolean }).admitsTurns = true;
    (f.adapter.send as ReturnType<typeof vi.fn>).mockImplementation(async (_key, message, turn) => {
      f.sent.push(`a:${message.content}`); receipt = turn.arrival.accepted; await admitted.promise;
    });
    const original = f.runtime.send('a', { type: 'human', content: '50' }, { seq: 50 });
    await vi.waitFor(() => expect(f.record).toHaveBeenCalledOnce());
    let recovered!: Promise<void>, ticket!: RecoveryTicket;
    start(run => { recovered = run('a', async current => {
      ticket = current;
      await f.runtime.send('a', { type: 'human', content: '50' }, { seq: 50, resume: true, recovery: current, onAccepted: () => {} });
    }); });
    await vi.waitFor(() => expect(receipt).toBeTypeOf('function'));
    const joinedReceipt = vi.fn();
    const joined = f.runtime.send('a', { type: 'human', content: '50' }, { seq: 50, resume: true, recovery: ticket, onAccepted: joinedReceipt });
    await Promise.resolve(); expect(f.sent).toEqual(['a:50']); expect(joinedReceipt).not.toHaveBeenCalled();
    receipt(); admitted.resolve(); await joined; await recovered; await original;
    expect(joinedReceipt).toHaveBeenCalledOnce(); expect(f.unrecord).toHaveBeenCalledOnce(); expect(f.sent).toEqual(['a:50']);
    f.runtime.dispose();
  });

  it('keeps journal ownership when a joined original is cancelled under an actual hold', async () => {
    const f = await fixture(), start = f.barrier.startupResumeByKey();
    const admits=vi.spyOn(f.barrier,'admit');
    const original = f.runtime.send('a', { type: 'human', content: '50' }, { seq: 50 }); original.catch(() => {});
    await vi.waitFor(() => expect(f.record).toHaveBeenCalledOnce());
    let recovered!: Promise<void>, held!: Extract<ReturnType<typeof f.barrier.hold>, { ok: true }>;
    const replayReceipt = vi.fn();
    start(run => {
      recovered = run('a', ticket => f.runtime.send('a', { type: 'human', content: '50' }, { seq: 50, resume: true, recovery: ticket, onAccepted: replayReceipt })); recovered.catch(() => {});
      const result = f.barrier.hold(60_000); if (!result.ok) throw new Error('hold failed'); held = result;
    });
    await vi.waitFor(() => expect(admits).toHaveBeenCalledTimes(2));
    const control = f.runtime.beginRecoveryControl('a'); await control.finish('failed');
    await expect(recovered).rejects.toThrow('recovery_cancelled'); await expect(original).rejects.toThrow('recovery_cancelled');
    f.barrier.release(held.token);
    expect(f.sent).toEqual([]); expect(replayReceipt).not.toHaveBeenCalled(); expect(f.unrecord).not.toHaveBeenCalled();
    expect(f.sessions.a.pendingMaintenanceTurns).toHaveLength(1); f.runtime.dispose();
  });

  it('does not let stale control completion release a replacement control gate', async () => {
    const f = await fixture(); const first = f.runtime.beginRecoveryControl('a'), second = f.runtime.beginRecoveryControl('a');
    const next = f.runtime.send('a', { type: 'human', content: 'new' });
    await expect(first.finish('ready')).rejects.toThrow('recovery_control_superseded');
    await second.finish('retry'); await Promise.resolve(); expect(f.sent).toEqual([]);
    await expect(f.runtime.retryRecovery('a')).rejects.toThrow('recovery_operation_unavailable');
    const third = f.runtime.beginRecoveryControl('a'); await third.finish('ready'); await next;
    expect(f.sent).toEqual(['a:new']); f.runtime.dispose();
  });

  it('holds ordinary internal spawn at its key and permits only current control acquisition', async () => {
    const f = await fixture(), stalled = deferred();
    const [old] = register(f, [['a', () => stalled.promise]]); old.catch(() => {});
    const before = (f.adapter.spawn as ReturnType<typeof vi.fn>).mock.calls.length;
    const pending = f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'ordinary' });
    await Promise.resolve(); expect(f.adapter.spawn).toHaveBeenCalledTimes(before);
    const control = f.runtime.beginRecoveryControl('a');
    pending.catch(() => {});
    await f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'control', recoveryTicket: control });
    await control.finish('ready'); await expect(pending).rejects.toThrow('recovery_cancelled'); await expect(old).rejects.toThrow('recovery_cancelled');
    f.runtime.dispose();
  });

  it.each(['reject', 'resolve'] as const)('keeps replacement idempotency when cancelled old send settles by %s', async settlement => {
    const f = await fixture(), old = deferred();
    (f.adapter.send as ReturnType<typeof vi.fn>).mockImplementation(async (_key, message) => { if (message.content === 'old') await old.promise; });
    const [attempt] = register(f, [['a', ticket => f.runtime.sendIdempotent('a', { type: 'human', content: 'old' }, 'operation_v1_old', { resume: true, recovery: ticket })]]); attempt.catch(() => {});
    await vi.waitFor(() => expect(f.adapter.send).toHaveBeenCalledOnce());
    const control = f.runtime.beginRecoveryControl('a'); await f.runtime.kill('a');
    await f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'replacement', recoveryTicket: control });
    await control.finish('ready'); await f.runtime.sendIdempotent('a', { type: 'human', content: 'new' }, 'operation_v1_new');
    if (settlement === 'reject') old.reject(new Error('old failed')); else old.resolve();
    await expect(attempt).rejects.toThrow('recovery_cancelled');
    await vi.waitFor(() => expect((f.adapter.send as ReturnType<typeof vi.fn>).mock.calls).toHaveLength(2));
    await f.runtime.sendIdempotent('a', { type: 'human', content: 'new' }, 'operation_v1_new');
    expect((f.adapter.send as ReturnType<typeof vi.fn>).mock.calls.filter(([, message]) => message.content === 'new')).toHaveLength(1); f.runtime.dispose();
  });

  it('does not clear a new instance after an older kill resolves', async () => {
    const f = await fixture(), killed = deferred();
    (f.adapter.kill as ReturnType<typeof vi.fn>).mockImplementationOnce(() => killed.promise);
    const oldKill = f.runtime.kill('a');
    await f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'replacement' });
    await f.runtime.sendIdempotent('a', { type: 'human', content: 'new' }, 'operation_v1_replacement');
    killed.resolve(); await oldKill;
    expect(f.runtime.get('a')?.sessionId).toBe('replacement');
    await f.runtime.sendIdempotent('a', { type: 'human', content: 'new' }, 'operation_v1_replacement');
    expect(f.adapter.send).toHaveBeenCalledOnce(); f.runtime.dispose();
  });

  it('replaces a stopped bot canonical without aborting turns already owned by its runtime', async () => {
    const f = await fixture(), old = deferred();
    let oldActive = true, ticket!: RecoveryTicket, first!: Promise<void>;
    const firstOwner = { isCurrent: () => oldActive }, secondOwner = { isCurrent: () => true };
    f.barrier.startupResumeByKey()(run => { first = run('a', async current => {
      ticket = current;
      await f.runtime.send('a', { type: 'human', content: 'already admitted' }, { resume: true, recovery: current });
      await old.promise;
    }, firstOwner); first.catch(() => {}); });
    await vi.waitFor(() => expect(f.sent).toEqual(['a:already admitted']));
    oldActive = false;
    const replacement = vi.fn(async () => {});
    f.runtime.registerRecovery('a', replacement, secondOwner);
    await expect(first).rejects.toThrow('recovery_owner_replaced');
    expect(ticket.isCurrent()).toBe(true); expect(ticket.canSubmit()).toBe(false);
    await expect(f.runtime.send('a', { type: 'human', content: 'late old submit' }, { resume: true, recovery: ticket })).rejects.toThrow('recovery_cancelled');
    const next = f.runtime.send('a', { type: 'human', content: 'new' });
    await f.runtime.runRecovery('a'); await next;
    expect(replacement).toHaveBeenCalledOnce(); expect(f.sent).toEqual(['a:already admitted', 'a:new']);
    old.resolve(); f.runtime.dispose();
  });

  it('refuses another live owner and preserves a current CONTROL identity during an allowed reload', async () => {
    const f = await fixture(); let live = true;
    const owner = { isCurrent: () => live }, replacementOwner = { isCurrent: () => true };
    let first!: Promise<void>;
    f.barrier.startupResumeByKey()(run => { first = run('a', async () => {}, owner); }); await first;
    expect(() => f.runtime.registerRecovery('a', async () => {}, replacementOwner)).toThrow('recovery_owner_conflict');
    const control = f.runtime.beginRecoveryControl('a'); live = false;
    const replacement = vi.fn(async () => {});
    f.runtime.registerRecovery('a', replacement, replacementOwner);
    expect(control.isCurrent()).toBe(true); expect(control.canSubmit()).toBe(true);
    await control.finish('retry'); await f.runtime.retryRecovery('a');
    expect(replacement).toHaveBeenCalledOnce(); f.runtime.dispose();
  });

  it('keeps true maintenance holds above control spawn permission', async () => {
    const f = await fixture(), hold = f.barrier.hold(60_000);
    if (!hold.ok) throw new Error('hold failed');
    const control = f.runtime.beginRecoveryControl('a');
    const before = (f.adapter.spawn as ReturnType<typeof vi.fn>).mock.calls.length;
    const spawn = f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'control', recoveryTicket: control });
    await Promise.resolve(); expect(f.adapter.spawn).toHaveBeenCalledTimes(before);
    f.barrier.release(hold.token); await spawn; await control.finish('ready'); f.runtime.dispose();
  });

  it.each(['failed', 'control'] as const)('does not grant an unscoped resume flag permission through a %s key gate', async state => {
    const f = await fixture();
    if (state === 'failed') await Promise.allSettled(register(f, [['a', async () => { throw new Error('still blocked'); }]]));
    else f.runtime.beginRecoveryControl('a');
    const unscoped = f.runtime.send('a', { type: 'human', content: 'unscoped resume' }, { resume: true });
    await Promise.resolve(); await Promise.resolve(); expect(f.sent).toEqual([]);
    const control = f.runtime.beginRecoveryControl('a'); await control.finish('ready'); await unscoped;
    f.runtime.dispose();
  });

  it('rejects using an A recovery ticket to submit or spawn in B', async () => {
    const f = await fixture();
    let ticket!: RecoveryTicket;
    const [attempt] = register(f, [['a', async current => {
      ticket = current;
      await expect(f.runtime.send('b', { type: 'human', content: 'wrong key' }, { resume: true, recovery: current })).rejects.toThrow('recovery_ticket_mismatch');
      await expect(f.runtime.spawn({ tenantId: 'b', runtime: 'cc', workspace: '/tmp/w', sessionId: 'wrong', recoveryTicket: current })).rejects.toThrow('recovery_ticket_mismatch');
    }]]); await attempt;
    expect(ticket.poolKey).toBe('a'); expect(f.sent).toEqual([]); f.runtime.dispose();
  });

  it('prevents an ordinary un-ticketed spawn from adopting after reset crosses its await', async () => {
    const f = await fixture(), done = deferred<ConversationProcess>();
    const stale = { ...f.processes.get('a')!, sessionId: 'late old spawn' };
    (f.adapter.spawn as ReturnType<typeof vi.fn>).mockImplementationOnce(async () => {
      const proc = await done.promise; f.processes.set('a', proc); return proc;
    });
    const old = f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'late old spawn' }); old.catch(() => {});
    await vi.waitFor(() => expect(f.adapter.spawn).toHaveBeenCalledTimes(4));
    const control = f.runtime.beginRecoveryControl('a'); done.resolve(stale);
    await expect(old).rejects.toThrow('recovery_cancelled');
    expect(f.adapter.kill).toHaveBeenCalledWith('a'); expect(f.runtime.get('a')).toBeUndefined();
    await control.finish('ready'); f.runtime.dispose();
  });

  it('invalidates an ordinary late adoption on bot reload but preserves an active control adoption', async () => {
    const f = await fixture(); let live = true;
    const owner = { isCurrent: () => live }, replacementOwner = { isCurrent: () => true };
    let registered!: Promise<void>; f.barrier.startupResumeByKey()(run => { registered = run('a', async () => {}, owner); }); await registered;
    const late = deferred<ConversationProcess>(), stale = { ...f.processes.get('a')!, sessionId: 'ordinary old' };
    (f.adapter.spawn as ReturnType<typeof vi.fn>).mockImplementationOnce(async () => { const proc = await late.promise; f.processes.set('a', proc); return proc; });
    const ordinary = f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'ordinary old' }); ordinary.catch(() => {});
    await vi.waitFor(() => expect(f.adapter.spawn).toHaveBeenCalledTimes(4));
    live = false; f.runtime.registerRecovery('a', async () => {}, replacementOwner);
    late.resolve(stale); await expect(ordinary).rejects.toThrow('recovery_cancelled');
    const control = f.runtime.beginRecoveryControl('a');
    const controlled = deferred<ConversationProcess>(), controlledProc = { ...stale, sessionId: 'control' };
    (f.adapter.spawn as ReturnType<typeof vi.fn>).mockImplementationOnce(async () => { const proc = await controlled.promise; f.processes.set('a', proc); return proc; });
    const adoption = f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'control', recoveryTicket: control });
    await vi.waitFor(() => expect(f.adapter.spawn).toHaveBeenCalledTimes(5));
    f.runtime.registerRecovery('a', async () => {}, replacementOwner);
    controlled.resolve(controlledProc); await adoption;
    await control.finish('retry'); await f.runtime.retryRecovery('a'); f.runtime.dispose();
  });

  it('cancels a never-receipted send and canonically replays its old pending record in the new control epoch', async () => {
    const f = await fixture();
    f.sessions.a.pendingMaintenanceTurns = [{ seq: 50, queuedAt: Date.now(), message: { type: 'human', content: '50' } }];
    const tickets: RecoveryTicket[] = [];
    (f.adapter as { admitsTurns: boolean }).admitsTurns = true;
    let calls = 0;
    (f.adapter.send as ReturnType<typeof vi.fn>).mockImplementation(async (_key, message, turn) => {
      if (++calls === 1) return new Promise<void>(() => {});
      f.sent.push(`a:${message.content}`); turn.arrival.accepted();
    });
    const [first] = register(f, [['a', async ticket => {
      tickets.push(ticket);
      await replayPendingTurns(f.state, 'a', (message, submit) => f.runtime.send('a', message, { ...submit, recovery: ticket }));
    }]]); first.catch(() => {});
    await vi.waitFor(() => expect(f.adapter.send).toHaveBeenCalledOnce());
    expect(f.sessions.a.pendingMaintenanceTurns).toHaveLength(1);
    const control = f.runtime.beginRecoveryControl('a'); await f.runtime.kill('a');
    await f.runtime.spawn({ tenantId: 'a', runtime: 'cc', workspace: '/tmp/w', sessionId: 'replacement', recoveryTicket: control });
    await control.finish('retry'); await expect(first).rejects.toThrow('recovery_cancelled');
    await f.runtime.retryRecovery('a');
    expect(tickets[0].signal.aborted).toBe(true); expect(tickets[1].signal).not.toBe(tickets[0].signal);
    expect(f.sessions.a.pendingMaintenanceTurns).toEqual([]); expect(f.sent).toEqual(['a:50']);
    expect(f.adapter.send).toHaveBeenCalledTimes(2); f.runtime.dispose();
  });

  it('refuses control until the only unsecured copy is durable in the old session', async () => {
    const f = await fixture(), start = f.barrier.startupResumeByKey();
    f.record.mockReturnValue(false);
    const hold = f.barrier.hold(60_000); if (!hold.ok) throw new Error('hold failed');
    let ticket!: RecoveryTicket, submitted!: Promise<void>, attempt!: Promise<void>;
    // Register while the hold is down, but take a new real hold inside discovery before the operation runs.
    f.barrier.release(hold.token);
    let held!: Extract<ReturnType<typeof f.barrier.hold>, { ok: true }>;
    start(run => {
      attempt = run('a', async current => {
        ticket = current;
        submitted = f.runtime.send('a', { type: 'human', content: 'only memory copy' }, { resume: true, recovery: current });
        await submitted;
      }); attempt.catch(() => {});
      const result = f.barrier.hold(60_000); if (!result.ok) throw new Error('hold failed'); held = result;
    });
    await vi.waitFor(() => expect(f.barrier.status().unsecured).toBe(1));
    expect(() => f.runtime.beginRecoveryControl('a')).toThrow('recovery_pending_unsecured');
    expect(ticket.isCurrent()).toBe(true); expect(ticket.canSubmit()).toBe(true);
    expect(f.barrier.status().unsecured).toBe(1); expect(f.sessions.a.pendingMaintenanceTurns).toBeUndefined();
    f.record.mockImplementation(turn => { persistQueuedTurns(f.state, [turn], Date.now()); return true; });
    const control = f.runtime.beginRecoveryControl('a');
    await expect(attempt).rejects.toThrow('recovery_cancelled');
    expect(ticket.isCurrent()).toBe(false); expect(f.barrier.status().unsecured).toBeUndefined();
    const oldPending = f.sessions.a.pendingMaintenanceTurns!;
    expect(oldPending).toHaveLength(1); expect(oldPending[0].message.content).toBe('only memory copy');
    expect(f.sessions.a.sessionId).toBe('a');
    // The controller can now archive the old pending list before opening a new session.
    f.sessions.a.forcedSessionResets = [{ sessionId: 'a', resetAt: new Date().toISOString(), pendingTurns: oldPending }];
    f.sessions.a.pendingMaintenanceTurns = []; f.sessions.a.sessionId = 'replacement';
    await control.finish('ready'); f.barrier.release(held.token);
    expect(f.sent).toEqual([]); expect(f.sessions.a.pendingMaintenanceTurns).toEqual([]);
    expect(f.sessions.a.forcedSessionResets[0].pendingTurns).toEqual(oldPending); f.runtime.dispose();
  });
});
