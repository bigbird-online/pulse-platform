/**
 * Shutdown bookkeeping for the channel resume path.
 *
 * A turn interrupted by this shutdown is recorded with its own interruption
 * time, so resume windows measure from the interruption instead of from the
 * last recorded activity (a long turn may have none for many minutes).
 */
import type { PersistedSession, StreamJsonMessage, TurnSubmitOptions, RecoveryTicket } from './types.js';
import type { QueuedTurn } from './maintenance-barrier.js';
import { bindHumanMessageProof, humanMessageProof } from './collaboration-capture.js';
import { verifiedHumanInputProof } from './scl-human-decision.js';

interface SessionState {
  getSession(poolKey: string): PersistedSession | undefined;
  getAllSessions(): Record<string, PersistedSession>;
  updateSession(poolKey: string, patch: Partial<PersistedSession>): void;
  flush(): void;
}

export function busyAtShutdown(state: SessionState): Set<string> {
  return new Set(Object.entries(state.getAllSessions())
    .filter(([, session]) => session.wasBusyAtShutdown).map(([key]) => key));
}

/** Stamp sessions this shutdown marked busy; earlier unresolved flags keep their time. */
export function stampShutdownInterrupts(state: SessionState, before: Set<string>, at: number): string[] {
  const stamped = [...busyAtShutdown(state)].filter(key => !before.has(key));
  for (const key of stamped) state.updateSession(key, { shutdownInterruptedAt: at });
  return stamped;
}

type PendingTurn = NonNullable<PersistedSession['pendingMaintenanceTurns']>[number];

/** Recovery advances on the real ownership receipt, not a potentially parked send promise. */
export function awaitRecoveryAdmission(
  send: (options: TurnSubmitOptions) => Promise<void>,
  options: TurnSubmitOptions,
  accepted: () => void,
): Promise<void> {
  return new Promise((resolve, reject) => {
    let taken=false,settled=false;
    const signal=options.recovery?.signal;
    const cleanup=()=>signal?.removeEventListener('abort',abort);
    const fail=(error:unknown)=>{if(settled)return;settled=true;cleanup();reject(error);};
    const abort=()=>fail(new Error('recovery_cancelled'));
    if(signal?.aborted){abort();return;}
    signal?.addEventListener('abort',abort,{once:true});
    const receipt=()=>{
      if(settled)return;
      if(options.recovery&&!options.recovery.isCurrent()){abort();return;}
      try{accepted();taken=true;settled=true;cleanup();resolve();}catch(error){fail(error);}
    };
    try {
      void send({...options,onAccepted:receipt}).then(()=>{
        if(!taken)fail(new Error('recovery_turn_not_accepted'));
      },error=>{
        if(!taken)fail(error);
        else console.warn({msg:'Recovery send failed after ownership transfer',error:String(error)});
      });
    }catch(error){fail(error);}
  });
}

/**
 * A session's pending turns, each with its own arrival number. Records from
 * before `seq` existed get one here, saved with them: in list order, at least
 * their time in microsecond units (the scale of nextTurnSeq) and above the
 * record before, so two records of one millisecond stay two turns.
 */
function numberedPendingTurns(state: SessionState, poolKey: string): Array<PendingTurn & { seq: number }> {
  const pending = state.getSession(poolKey)?.pendingMaintenanceTurns ?? [];
  if (pending.every(turn => turn.seq !== undefined)) return pending as Array<PendingTurn & { seq: number }>;
  let last = -Infinity;
  const numbered = pending.map(turn => {
    const seq = turn.seq ?? Math.max(turn.queuedAt * 1000, last + 1);
    last = seq;
    return { ...turn, seq };
  });
  state.updateSession(poolKey, { pendingMaintenanceTurns: numbered });
  state.flush();
  return numbered;
}

/**
 * Turns still waiting at the maintenance barrier or in a runtime queue were
 * accepted from the user but never dispatched. Each goes, complete, into its
 * session's own pending list, kept in arrival order (the global arrival
 * number, so turns recorded by the barrier and by a runtime interleave
 * correctly); a turn already recorded under its arrival number is not
 * recorded twice. The interrupted-turn fields belong to the runtime callbacks.
 */
export function persistQueuedTurns(state: SessionState, turns: QueuedTurn[], at: number): string[] {
  const recorded = new Set<string>();
  for (const turn of turns) {
    const session = state.getSession(turn.tenantId);
    if (!session) continue;
    const pending = numberedPendingTurns(state, turn.tenantId);
    recorded.add(turn.tenantId);
    if (pending.some(existing => existing.seq === turn.seq)) continue;
    // The proof lives beside the message object, which JSON drops: it is recorded with the turn.
    const proof = humanMessageProof(turn.message);
    state.updateSession(turn.tenantId, {
      shutdownInterruptedAt: session.shutdownInterruptedAt ?? at,
      pendingMaintenanceTurns: [...pending, { queuedAt: turn.queuedAt, seq: turn.seq, message: turn.message,
        ...(proof ? { humanInput: { ref: proof.ref, observedAtMs: proof.observedAtMs } } : {}) }]
        .sort((a, b) => a.seq - b.seq),
    });
  }
  return [...recorded];
}

/**
 * Record one runtime's turns still queued at shutdown for its session. A
 * session unknown to state cannot be resumed; that is logged, not hidden.
 */
export function recordQueuedAtShutdown(
  state: SessionState | undefined, tenantId: string, runtime: string,
  turns: Array<{ queuedAt: number; seq: number; message: StreamJsonMessage }>,
): void {
  if (turns.length === 0) return;
  const recorded = state
    ? persistQueuedTurns(state, turns.map(turn => ({ tenantId, runtime, queuedAt: turn.queuedAt, seq: turn.seq, message: turn.message })), Date.now())
    : [];
  if (recorded.length === 0) {
    console.warn({ ts: new Date().toISOString(), level: 'warn', msg: 'queued turns at shutdown for an unknown session; not recorded',
      tenantId, runtime, count: turns.length });
  }
}

/**
 * Dispatch a session's pending turns in arrival order, each under its own
 * arrival number. A record leaves the list when the runtime accepts the turn
 * (see TurnArrival), not from a copy read before the send: a shutdown during
 * the replay hands a turn it had accepted back under the same number, so no
 * turn is lost or recorded twice. The next record goes out once the runtime
 * accepted the previous one; the runtime queues keep the order,
 * and a turn recorded by a closed barrier does not hold up the rest. A send
 * failing before its receipt keeps its record for the next attempt.
 */
export async function replayPendingTurns(
  state: SessionState, poolKey: string,
  send: (message: StreamJsonMessage, options: TurnSubmitOptions) => Promise<void>,
  recovery?: RecoveryTicket,
): Promise<number> {
  const attempted=new Set<number>();
  let replayed=0;
  for(;;){
    const record=numberedPendingTurns(state,poolKey).find(turn=>!attempted.has(turn.seq));
    if(!record)return replayed;
    const seq=record.seq;
    attempted.add(seq);
    const message=withRecordedProof(record,poolKey);
    await awaitRecoveryAdmission(options=>send(message,options),{seq,resume:true,recovery},
      ()=>removePendingTurn(state,poolKey,seq));
    replayed++;
  }
}

/**
 * A new object for the recorded message, never the record's own: in the same
 * process that object still carries the proof bound to it at arrival. The
 * proof is bound to the copy only once Host custody verifies it for this
 * conversation; otherwise the copy goes without one, its text unchanged.
 */
function withRecordedProof(record: PendingTurn, poolKey: string): StreamJsonMessage {
  const message = { ...record.message };
  const proof = record.humanInput && verifiedHumanInputProof(record.humanInput, poolKey);
  if (proof) bindHumanMessageProof(message, proof);
  return message;
}

function removePendingTurn(state: SessionState, poolKey: string, seq: number): void {
  const pending = numberedPendingTurns(state, poolKey);
  if (!pending.some(turn => turn.seq === seq)) return;
  state.updateSession(poolKey, { pendingMaintenanceTurns: pending.filter(turn => turn.seq !== seq) });
  state.flush();
}

/**
 * Take back a turn the switch barrier recorded at arrival, once the runtime
 * accepted it in this process. With nothing else left to resume,
 * the interruption time it set goes too, so a later shutdown measures its
 * resume window from its own interruption.
 */
export function unrecordPendingTurn(state: SessionState, poolKey: string, seq: number): void {
  removePendingTurn(state, poolKey, seq);
  const session = state.getSession(poolKey);
  if (session && !session.wasBusyAtShutdown && !(session.pendingMaintenanceTurns?.length)) {
    state.updateSession(poolKey, { shutdownInterruptedAt: undefined });
    state.flush();
  }
}


/** Strict custody confirmation. On failure the caller keeps the original owner frozen.
 * A rename may already have succeeded; retry these same seqs rather than rolling state back. */
export function persistCustodyStrict(
  state: import('./types.js').StateManager,
  batches: readonly import('./turn-custody.js').CustodyBatch[],
): void {
  const turns=batches.flatMap(batch=>batch.turns.map(turn=>({tenantId:batch.tenantId,runtime:batch.runtime,...turn})));
  const keys=new Set(batches.filter(batch=>batch.turns.length||batch.interruption).map(batch=>batch.tenantId));
  if([...keys].some(key=>!state.getSession(key)))throw new Error('custody_session_unavailable');
  persistQueuedTurns(state,turns,Date.now());
  for(const batch of batches)if(batch.interruption){
    const current=state.getSession(batch.tenantId)!;
    state.updateSession(batch.tenantId,{wasBusyAtShutdown:true,
      interruptedUserMessage:batch.interruption.messageText??current.interruptedUserMessage,
      shutdownInterruptedAt:current.shutdownInterruptedAt??Date.now()});
  }
  state.flushStrict();
}
