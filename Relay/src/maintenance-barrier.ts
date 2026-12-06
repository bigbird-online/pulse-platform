/**
 * Maintenance barrier for a deployment's restart decision.
 *
 * While held, new conversation turns wait in arrival order instead of being
 * dispatched, and no scheduled or manual job run is claimed. Each hold has its
 * own token: only that token renews or releases it, so one deployment can never
 * release another's hold. A release (explicit, or the hold's own expiry when the
 * deployer goes away) dispatches the waiting turns.
 *
 * At shutdown the barrier closes: waiting turns, and every turn that still
 * arrives afterwards, go to a sink that records them for the channel resume
 * path at the moment they arrive; none is dispatched to the stopping runtime.
 *
 * The durable switch barrier (switch-barrier.ts) closes the same gate and
 * never opens by itself. While it blocks, a waiting turn gets no admission
 * receipt when a durable upstream record (channel intake journal, pending
 * list, durable entry) still holds it; any other waiting turn is written to
 * its session's pending list at arrival. A crash therefore loses no turn; on
 * shutdown the first kind stays with its record, the second is already saved.
 * A recorded turn leaves the pending list on the runtime's admission receipt,
 * not on release: a dispatch failing before the receipt keeps it for replay.
 * A turn whose only copy is in memory and whose write failed is `unsecured`:
 * the switch barrier is not granted (acquire answers `pending_unsecured`, a
 * retry writes again) and the restart decision counts it.
 *
 * When intake opens, an open listener may return the resume pass (a promise).
 * Until it settles only the turns it sends pass; every other turn waits,
 * kept durable as under the switch barrier. Then the waiting turns go out in
 * arrival order, so turns recorded by an earlier process run before later ones.
 * The startup resume gate (startupResume) holds that state from before intake
 * opens until the startup resume pass settles, however early a release comes.
 * Conversation-scoped startup recovery instead holds intake only until all
 * tasks are synchronously registered; a task then holds only its own key.
 * Failure keeps that key blocked until a successful canonical retry or a
 * current explicit control confirms it is ready.
 */
import { randomUUID } from 'node:crypto';
import type { RecoveryControl, RecoveryOwner, RecoveryTaskRunner, RecoveryTicket, StreamJsonMessage, TurnArrival } from './types.js';
import type { SwitchBarrierStore, SwitchClaim, SwitchResult, SwitchStatus } from './switch-barrier.js';

export const MAINTENANCE_HOLD_MAX_MS = 10 * 60 * 1000;

// Starts from the clock (in microsecond units) so a later process numbers
// above the turns an earlier one recorded.
let lastTurnSeq = Date.now() * 1000;

/** Next arrival number of a turn: strictly increasing within the process. */
export function nextTurnSeq(): number {
  lastTurnSeq = Math.max(lastTurnSeq + 1, Date.now() * 1000);
  return lastTurnSeq;
}

export interface QueuedTurn {
  tenantId: string;
  runtime: string;
  queuedAt: number;
  /** Arrival number; orders recorded turns, identifies a replayed one. */
  seq: number;
  /** The complete message, attachments included; never reported outward. */
  message: StreamJsonMessage;
}

export interface MaintenanceStatus {
  /** The short deployment hold only (unchanged meaning). */
  held: boolean;
  expiresAt?: number;
  /** Tenants and runtimes only; message text never leaves the process. */
  queued: Array<{ tenantId: string; runtime: string }>;
  /** Barrier plus runtime owners without strict custody confirmation (absent when none). */
  unsecured?: number;
  /** Present with a switch store or a wired runtime custody coordinator. */
  capabilities?: string[];
  /** A real hold closes intake (present with either capability above). */
  blocking?: boolean;
  switch?: SwitchStatus;
  /** Confirmation under the current real hold; absent outside a hold or without runtime wiring. */
  custody?: { confirmed: boolean };
  /** Recovery is local to each conversation; a failed one remains blocked. */
  recovery?: { discovering: boolean; conversations: Array<{ tenantId: string; state: 'recovering' | 'blocked' }> };
}

/** `held_here`: the resume pass sent the record of a turn already waiting here; not dispatched again. */
export type Admission = 'dispatch' | 'held_here';

export type HoldResult =
  | { ok: true; token: string; status: MaintenanceStatus }
  | { ok: false; error: 'held_by_another' | 'closed'; status: MaintenanceStatus };

export interface MaintenanceBarrier {
  /** Without a token: a new hold, refused while another one is held. With
   *  the token of the current hold: a renewal. */
  hold(ttlMs: number, token?: string): HoldResult;
  /** Releases only the hold that `token` names. */
  release(token: string): boolean;
  /** True while any barrier (short hold, switch barrier, shutdown) admits no new work. */
  isHeld(): boolean;
  /** True while the durable switch barrier blocks (held, expired_unreleased or invalid). */
  switchBlocking(): boolean;
  /** True when `token` names the hold in force. */
  owns(token: string): boolean;
  /** Resolves at once unless held or resuming; then when released. A turn
   *  held or recorded here is accepted (see TurnArrival). */
  admit(tenantId: string, runtime: string, message: StreamJsonMessage, arrival?: TurnArrival): Promise<Admission>;
  /** Shutdown: hand waiting and later turns to `sink`; nothing is dispatched. */
  close(sink: (turn: QueuedTurn) => void): void;
  status(): MaintenanceStatus;
  /** The durable switch barrier; undefined without a store. */
  readonly switchBarrier?: SwitchBarrierStore;
  /** Takes the switch barrier, then writes every waiting turn that must be
   *  durable. `pending_unsecured` when one held only in memory could not be
   *  written: the barrier stays held, the same acquire retries the write. */
  acquireSwitch(request: SwitchClaim & { leaseMs: unknown }): SwitchResult;
  /** Renew/recover the durable hold and synchronously retry strict turn custody. */
  renewSwitch(request: SwitchClaim & { leaseMs: unknown }): SwitchResult;
  /** Startup: from now until the pass handed to the returned function settles,
   *  only resume turns pass (as while resuming). The pass runs at once, or
   *  when intake opens if a barrier is in force; call before intake starts. */
  startupResume(): (pass: () => void | Promise<unknown>) => 'now' | 'deferred';
  /** Register all startup tasks synchronously before opening unrelated conversations.
   * Registration errors reject the affected plans and keep their keys blocked;
   * they are logged rather than escaping the startup callback. */
  startupResumeByKey(): (discover: (run: RecoveryTaskRunner) => void) => 'now' | 'deferred';
  /** Drive only this key's registered fresh-state canonical recovery. */
  runRecovery(poolKey: string): Promise<void>;
  /** A transient plan is used only when no canonical plan is registered; it is never installed. */
  retryRecovery(poolKey: string, missingPlan?: Parameters<RecoveryTaskRunner>[1]): Promise<void>;
  /** A current recover/control ticket may cross its own key gate, never a real maintenance hold. */
  waitForRecovery(poolKey: string, ticket?: RecoveryTicket): Promise<void>;
  /** Explicit control invalidates the old epoch but holds this key until its identity-checked finish. */
  beginRecoveryControl(poolKey: string,beforeCommit?:()=>void): RecoveryControl;
  /** Register one fresh-state canonical plan; another live bot owner cannot overwrite it. */
  registerRecovery(poolKey: string, operation: Parameters<RecoveryTaskRunner>[1], owner: RecoveryOwner): void;
  /** Called each time intake opens again (every barrier gone). A returned
   *  promise is a resume pass: other turns wait until it settles. */
  onOpen(listener: () => void | Promise<unknown>): void;
}

export interface MaintenanceBarrierOptions {
  /** Durable switch barrier (see switch-barrier.ts). */
  switchBarrier?: SwitchBarrierStore;
  /** Writes a turn with no durable upstream record into its session's
   *  pending list; true when it was written durably. */
  recordTurn?: (turn: QueuedTurn) => boolean;
  /** Removes that record again once the runtime accepted the turn. */
  unrecordTurn?: (turn: QueuedTurn) => void;
  /** Wired only when all runtime owners support synchronous freeze/strict handover. */
  custody?: { prepare(): void; unsecured(): number; release(): void };
}

interface WaitingTurn extends QueuedTurn {
  resolve: (admission: Admission) => void;
  reject: (error: Error) => void;
  arrival?: TurnArrival;
  originalReceipt?: () => void;
  accepted: boolean;
  recorded: boolean;
  recordTried?: boolean;
  unsecured?: boolean;
  phase: 'waiting' | 'dispatching' | 'admitted' | 'cancelled';
  recovery?: RecoveryTicket;
  detachAbort?: () => void;
  joins: Array<{ arrival: TurnArrival; resolve: (value: Admission) => void; reject: (error: Error) => void }>;
}

export function createMaintenanceBarrier(now: () => number = Date.now, options: MaintenanceBarrierOptions = {}): MaintenanceBarrier {
  let token: string | undefined, expiresAt: number | undefined;
  let timer: ReturnType<typeof setTimeout> | undefined;
  let sink: ((turn: QueuedTurn) => void) | undefined;
  const waiting: WaitingTurn[] = [];
  // One owner remains indexed from waiting through the actual runtime receipt.
  const admissions = new Map<string, WaitingTurn>();
  const store = options.switchBarrier;
  const openListeners: Array<() => void | Promise<unknown>> = [];
  let resuming = 0, discovering = 0;
  let keyedRecoveryUsed = false;
  const changes = new Set<() => void>();
  type Operation = Parameters<RecoveryTaskRunner>[1];
  type Attempt = { active: boolean; ticket: RecoveryTicket; promise: Promise<void>; cancel: (error: Error) => void };
  type Control = { active: boolean; ticket: RecoveryControl };
  type KeyRecovery = {
    poolKey: string;
    canonical?: Operation;
    owner?: RecoveryOwner;
    state: 'blocked' | 'recovering' | 'ready' | 'control';
    epoch: AbortController;
    attempt?: Attempt;
    control?: Control;
  };
  const keys = new Map<string, KeyRecovery>();
  const processOwner: RecoveryOwner = { isCurrent: () => true };
  let custodyPrepared = false, custodyUnconfirmed = false, custodyFrozen = false, custodyRevision = 0;
  const switchBlocking = (): boolean => store?.blocking() ?? false;
  const blocking = (): boolean => token !== undefined || sink !== undefined || switchBlocking();
  const id = (key: string, seq: number): string => JSON.stringify([key, seq]);
  const plain = ({ tenantId, runtime, queuedAt, seq, message }: WaitingTurn): QueuedTurn =>
    ({ tenantId, runtime, queuedAt, seq, message });
  const changed = (): void => { for (const wake of [...changes]) wake(); };
  const heldForKey = (key: string): boolean => discovering > 0 || (!!keys.get(key) && keys.get(key)!.state !== 'ready');
  const current = (ticket: RecoveryTicket | undefined): boolean => !ticket || ticket.isCurrent();
  const scopedTicket = (key: string, ticket: RecoveryTicket | undefined): boolean => {
    const entry = keys.get(key);
    return !!entry && !!ticket && ticket.poolKey === key && ticket.signal === entry.epoch.signal && ticket.isCurrent() && ticket.canSubmit();
  };
  const recoveryAdmission = (key: string, arrival?: TurnArrival): boolean => !!arrival?.resume
    && (!keys.has(key) || !heldForKey(key) || scopedTicket(key, arrival.recovery));

  function status(): MaintenanceStatus {
    const base: MaintenanceStatus = {
      held: token !== undefined,
      ...(token !== undefined ? { expiresAt } : {}),
      queued: waiting.map(({ tenantId, runtime }) => ({ tenantId, runtime })),
      ...(keyedRecoveryUsed ? { recovery: { discovering: discovering > 0,
        conversations: [...keys].filter(([, key]) => key.state !== 'ready').map(([tenantId, key]) => ({ tenantId,
          state: key.state === 'recovering' ? 'recovering' as const : 'blocked' as const })) } } : {}),
    };
    const unsecured = [...admissions.values()].filter(turn => turn.unsecured).length + runtimeUnsecured();
    if (unsecured) base.unsecured = unsecured;
    if(options.custody&&blocking())base.custody={confirmed:custodyPrepared&&unsecured===0};
    return store||options.custody ? { ...base,
      capabilities: ['maintenance-hold/1', ...(store?['switch-barrier/1']:[]), ...(options.custody?['turn-custody/1']:[])],
      blocking: blocking(), ...(store?{switch:store.status()}:{}) } : base;
  }

  function runtimeUnsecured(): number {
    if(!options.custody)return 0;
    let count:number;
    try{
      const result=options.custody.unsecured() as unknown;
      synchronous(result,'custody_status_must_be_synchronous');count=result as number;
      if(!Number.isSafeInteger(count)||count<0)throw new Error('custody_status_unknown');
    }catch{custodyPrepared=false;custodyUnconfirmed=true;count=1;}
    return custodyUnconfirmed?Math.max(1,count):count;
  }
  function synchronous(result:unknown, message:string):void{
    if(result&&typeof(result as Promise<unknown>).then==='function'){
      void Promise.resolve(result).catch(()=>{});throw new Error(message);
    }
  }
  function prepareCustody(saveBarrier:()=>number=()=>secureWaiting()):boolean{
    custodyRevision++;
    let failed=false,failure:unknown;
    if(options.custody){
      custodyPrepared=false;custodyUnconfirmed=true;custodyFrozen=true;
      try{synchronous(options.custody.prepare(),'custody_prepare_must_be_synchronous');}catch(error){failed=true;failure=error;}
    }
    let local:number;
    try{local=saveBarrier();}catch(error){failed=true;failure??=error;local=1;}
    // Read the actual external count independently of a previous failed attempt.
    custodyUnconfirmed=false;
    const external=runtimeUnsecured();
    const confirmed=!failed&&local===0&&external===0;
    custodyPrepared=confirmed;
    // Known local/external counts already account for their owners. Reserve
    // the synthetic unknown owner for an exception or unreadable hook result.
    if(options.custody)custodyUnconfirmed=custodyUnconfirmed||failed;
    if(failed)console.error({ts:new Date().toISOString(),level:'error',module:'maintenance-barrier',
      msg:'strict turn custody is not confirmed; hold retained',error:String(failure)});
    return confirmed;
  }
  function releaseCustody():void{
    if(!options.custody||!custodyFrozen||blocking())return;
    custodyPrepared=false;
    try{synchronous(options.custody.release(),'custody_release_must_be_synchronous');custodyFrozen=false;}
    catch(error){custodyUnconfirmed=true;console.error({ts:new Date().toISOString(),level:'error',module:'maintenance-barrier',
      msg:'runtime maintenance release failed; custody remains unsafe',error:String(error)});}
  }

  function secure(turn: WaitingTurn): boolean {
    if (turn.recorded) return true;
    if (!turn.accepted && turn.arrival?.owned) return true;
    if (options.recordTurn) {
      turn.recordTried = true;
      try { turn.recorded = options.recordTurn(plain(turn)); } catch { turn.recorded = false; }
    }
    turn.unsecured = !turn.recorded;
    if (turn.unsecured) console.error({ ts: new Date().toISOString(), level: 'error', module: 'maintenance-barrier',
      msg: 'turn waiting at the barrier could not be recorded durably; only memory holds it, restart unsafe', tenantId: turn.tenantId });
    if (!turn.accepted && turn.recorded) { turn.accepted = true; turn.originalReceipt?.(); }
    return turn.recorded;
  }

  function forget(turn: WaitingTurn): void {
    const index = waiting.indexOf(turn);
    if (index >= 0) waiting.splice(index, 1);
    if (admissions.get(id(turn.tenantId, turn.seq)) === turn) admissions.delete(id(turn.tenantId, turn.seq));
    turn.detachAbort?.();
  }

  function cancelTurn(turn: WaitingTurn, error = new Error('recovery_cancelled')): void {
    turn.phase = 'cancelled';
    turn.detachAbort?.();
    // If this is the only copy, keep it visible and restart-unsafe until a durable retry succeeds.
    if (!turn.unsecured) forget(turn);
    turn.reject(error);
    for (const join of turn.joins.splice(0)) join.reject(error);
  }

  function bindRecovery(turn: WaitingTurn, ticket: RecoveryTicket): void {
    turn.detachAbort?.();
    turn.recovery = ticket;
    if (turn.arrival) { turn.arrival.recovery = ticket; turn.arrival.resume = true; }
    const abort = (): void => cancelTurn(turn);
    ticket.signal.addEventListener('abort', abort, { once: true });
    turn.detachAbort = () => ticket.signal.removeEventListener('abort', abort);
    if (!ticket.isCurrent()) abort();
  }

  function secureWaiting(poolKey?: string): number {
    let left = 0;
    for (const turn of [...admissions.values()]) {
      if (poolKey !== undefined && turn.tenantId !== poolKey) continue;
      if (!secure(turn)) left++;
      else if (turn.phase === 'cancelled' || !current(turn.recovery)) cancelTurn(turn);
    }
    return left;
  }

  function runtimeAccepted(turn: WaitingTurn): void {
    if (turn.phase === 'admitted' || turn.phase === 'cancelled' || !current(turn.recovery)) return;
    turn.phase = 'admitted';
    forget(turn);
    // One deletion for the original record; replay receipt removal is idempotent in the pending list.
    if (turn.recorded || turn.recordTried) options.unrecordTurn?.(plain(turn));
    if (!turn.accepted) { turn.accepted = true; turn.originalReceipt?.(); }
    for (const join of turn.joins.splice(0)) {
      if (!current(join.arrival.recovery)) { join.reject(new Error('recovery_cancelled')); continue; }
      join.arrival.accepted();
      join.resolve('held_here');
    }
  }

  function dispatch(turn: WaitingTurn): void {
    if (turn.phase === 'cancelled' || !current(turn.recovery) || (turn.recovery && !turn.recovery.canSubmit())) { cancelTurn(turn); return; }
    turn.phase = 'dispatching';
    if (turn.arrival) {
      turn.arrival.accepted = () => runtimeAccepted(turn);
      turn.arrival.failed = error => {
        if (turn.phase !== 'admitted') cancelTurn(turn, error instanceof Error ? error : new Error('runtime_admission_failed'));
      };
    }
    else runtimeAccepted(turn); // A direct barrier caller has no later runtime receipt channel.
    turn.resolve('dispatch');
  }

  function drain(): void {
    if (blocking()) return;
    waiting.sort((a, b) => a.seq - b.seq);
    for (const turn of [...waiting]) {
      if (turn.phase === 'cancelled') continue;
      // A failed strict write may already have reached the session file.
      // Release cannot choose a second owner while that result is unknown.
      if(options.custody&&turn.unsecured)continue;
      if (!(recoveryAdmission(turn.tenantId, turn.arrival) || (resuming === 0 && !heldForKey(turn.tenantId)))) continue;
      const index = waiting.indexOf(turn);
      if (index >= 0) waiting.splice(index, 1);
      dispatch(turn);
    }
  }

  function settle(): void { resuming--; drain(); changed(); }
  function maybeOpen(): void {
    if (blocking()) return;
    for (const listener of openListeners) {
      try {
        const pass = listener();
        if (pass && typeof pass.then === 'function') {
          resuming++;
          pass.then(settle, error => {
            console.error({ ts: new Date().toISOString(), level: 'error', module: 'maintenance-barrier', msg: 'resume pass failed', error: String(error) });
            settle();
          });
        }
      } catch (error) {
        console.error({ ts: new Date().toISOString(), level: 'error', module: 'maintenance-barrier', msg: 'open listener failed', error: String(error) });
      }
    }
    drain(); changed();
  }
  function openHold(): void {
    if (timer) clearTimeout(timer);
    timer = undefined; token = undefined; expiresAt = undefined; releaseCustody(); maybeOpen();
  }
  function entryFor(poolKey: string): KeyRecovery {
    let entry = keys.get(poolKey);
    if (!entry) { entry = { poolKey, state: 'blocked', epoch: new AbortController() }; keys.set(poolKey, entry); }
    return entry;
  }
  function ticketFor(entry: KeyRecovery, active: () => boolean): RecoveryTicket {
    const epoch = entry.epoch;
    return { poolKey: entry.poolKey, signal: epoch.signal, isCurrent: () => !epoch.signal.aborted && entry.epoch === epoch,
      canSubmit: () => active() && !epoch.signal.aborted && entry.epoch === epoch };
  }
  function changePromise(ticket?: RecoveryTicket): Promise<void> {
    return new Promise((resolve, reject) => {
      const cleanup = (): void => { changes.delete(wake); ticket?.signal.removeEventListener('abort', abort); };
      const wake = (): void => { cleanup(); resolve(); };
      const abort = (): void => { cleanup(); reject(new Error('recovery_cancelled')); };
      changes.add(wake);
      ticket?.signal.addEventListener('abort', abort, { once: true });
      if (ticket && !ticket.isCurrent()) abort();
    });
  }
  async function waitForRecovery(poolKey: string, ticket?: RecoveryTicket): Promise<void> {
    for (;;) {
      if (ticket && (ticket.poolKey !== poolKey || ticket.signal !== keys.get(poolKey)?.epoch.signal)) throw new Error('recovery_ticket_mismatch');
      if (ticket && (!ticket.isCurrent() || !ticket.canSubmit())) throw new Error('recovery_cancelled');
      if (!blocking() && discovering === 0 && (!heldForKey(poolKey) || scopedTicket(poolKey, ticket))) return;
      await changePromise(ticket);
    }
  }
  function driveRecovery(poolKey: string, missingPlan?: Operation): Promise<void> {
    if (sink) return Promise.reject(new Error('recovery_closed'));
    const operation = keys.get(poolKey)?.canonical ?? missingPlan;
    if (!operation) return Promise.reject(new Error('recovery_operation_unavailable'));
    const entry = entryFor(poolKey);
    if (entry.control?.active) return Promise.reject(new Error('recovery_control_active'));
    if (entry.owner && !entry.owner.isCurrent()) {
      if (entry.attempt) { entry.attempt.active = false; entry.attempt.cancel(new Error('recovery_owner_inactive')); entry.attempt = undefined; }
      entry.state = 'blocked'; changed();
      return Promise.reject(new Error('recovery_owner_inactive'));
    }
    if (entry.attempt?.active) return entry.attempt.promise;
    if (secureWaiting(poolKey) > 0) return Promise.reject(new Error('recovery_pending_unsecured'));
    if (entry.epoch.signal.aborted) entry.epoch = new AbortController();
    entry.state = 'recovering';
    const attempt = { active: true } as Attempt;
    const owner = entry.owner;
    attempt.ticket = ticketFor(entry, () => attempt.active && entry.attempt === attempt && (!owner || owner.isCurrent()));
    entry.attempt = attempt;
    let detach = (): void => {};
    const aborted = new Promise<never>((_resolve, reject) => {
      const abort = (): void => reject(new Error('recovery_cancelled'));
      attempt.cancel = reject;
      attempt.ticket.signal.addEventListener('abort', abort, { once: true });
      detach = () => attempt.ticket.signal.removeEventListener('abort', abort);
    });
    const work = Promise.resolve().then(async () => {
      if (!attempt.ticket.canSubmit()) throw new Error('recovery_cancelled');
      await operation(attempt.ticket);
    });
    attempt.promise = Promise.race([work, aborted]).then(() => {
      if (!attempt.ticket.canSubmit()) throw new Error('recovery_cancelled');
      attempt.active = false; entry.attempt = undefined; entry.state = 'ready';
      drain(); changed();
    }).catch(error => {
      attempt.active = false;
      if (entry.attempt === attempt) { entry.attempt = undefined; entry.state = 'blocked'; changed(); }
      throw error;
    }).finally(detach);
    return attempt.promise;
  }
  function registerRecovery(poolKey: string, canonical: Operation, owner: RecoveryOwner): void {
    if (!owner.isCurrent()) throw new Error('recovery_owner_inactive');
    const entry = entryFor(poolKey);
    if (entry.owner && entry.owner !== owner && entry.owner.isCurrent()) throw new Error('recovery_owner_conflict');
    if (entry.attempt) {
      entry.attempt.active = false; entry.attempt.cancel(new Error('recovery_owner_replaced')); entry.attempt = undefined;
    }
    // Replacing a bot registration revokes submission/adoption, not the epoch
    // of turns the runtime already owns. Only explicit control/shutdown aborts it.
    entry.canonical = canonical; entry.owner = owner;
    if (!entry.control?.active) entry.state = 'blocked';
    for (const turn of [...admissions.values()]) if (turn.tenantId === poolKey && turn.recovery && !turn.recovery.canSubmit()) cancelTurn(turn);
    changed();
  }
  function beginRecoveryControl(poolKey: string,beforeCommit?:()=>void): RecoveryControl {
    if (sink) throw new Error('recovery_closed');
    if(options.custody&&blocking())throw new Error('maintenance_in_progress');
    // Reset/kill must not move the session boundary while the old session's
    // sole copy still exists only here. Persist it before changing any epoch.
    if (secureWaiting(poolKey) > 0) throw new Error('recovery_pending_unsecured');
    const prepared=beforeCommit?.() as unknown;
    if(prepared&&typeof (prepared as Promise<unknown>).then==='function'){void Promise.resolve(prepared).catch(()=>{});throw new Error('control_prepare_must_be_synchronous');}
    keyedRecoveryUsed = true;
    const entry = entryFor(poolKey);
    if (entry.control) entry.control.active = false;
    if (entry.attempt) entry.attempt.active = false;
    entry.epoch.abort();
    entry.epoch = new AbortController();
    entry.attempt = undefined;
    entry.state = 'control';
    const control = { active: true } as Control;
    const base = ticketFor(entry, () => control.active && entry.control === control);
    control.ticket = { ...base, async finish(outcome) {
      if (!control.active || entry.control !== control || !base.isCurrent()) throw new Error('recovery_control_superseded');
      control.active = false; entry.control = undefined;
      entry.state = outcome === 'ready' ? 'ready' : 'blocked';
      if (outcome === 'failed') entry.epoch.abort();
      drain(); changed();
    } };
    entry.control = control;
    changed();
    return control.ticket;
  }
  store?.onChange(() => { if (switchBlocking()) prepareCustody(); else {releaseCustody();maybeOpen();} });

  return {
    hold(ttlMs, requested) {
      if (sink) return { ok: false, error: 'closed', status: status() };
      if (token !== undefined && requested !== token) return { ok: false, error: 'held_by_another', status: status() };
      const ttl = Math.min(Math.max(1000, Number.isFinite(ttlMs) ? ttlMs : 0), MAINTENANCE_HOLD_MAX_MS);
      token = token ?? randomUUID(); expiresAt = now() + ttl;
      if (timer) clearTimeout(timer);
      timer = setTimeout(openHold, ttl); timer.unref?.();
      if(options.custody)prepareCustody();
      return { ok: true, token, status: status() };
    },
    release(requested) { if (token === undefined || requested !== token) return false; openHold(); return true; },
    isHeld: blocking, switchBlocking, owns: requested => token !== undefined && requested === token,
    admit(tenantId, runtime, message, arrival) {
      if (arrival?.recovery && (arrival.recovery.poolKey !== tenantId || arrival.recovery.signal !== keys.get(tenantId)?.epoch.signal))
        return Promise.reject(new Error('recovery_ticket_mismatch'));
      if (arrival?.recovery && (!arrival.recovery.isCurrent() || !arrival.recovery.canSubmit())) return Promise.reject(new Error('recovery_cancelled'));
      const original = arrival?.resume ? admissions.get(id(tenantId, arrival.seq)) : undefined;
      if (original && original.phase !== 'cancelled') {
        return new Promise<Admission>((resolve, reject) => {
          original.joins.push({ arrival: arrival!, resolve, reject });
          if (arrival!.recovery) bindRecovery(original, arrival!.recovery);
          else if (original.arrival) original.arrival.resume = true;
          secure(original);
          drain();
        });
      }
      if (!blocking() && (recoveryAdmission(tenantId, arrival) || (resuming === 0 && !heldForKey(tenantId)))) return Promise.resolve('dispatch');
      if(options.custody&&blocking()){
        // After the final deployment confirmation, intake cannot introduce a
        // new sole owner or an uncertain partial pending write. The caller
        // keeps an unaccepted turn; durable upstream owners wait without ack.
        if(!arrival?.owned)return Promise.reject(new Error('turn_custody_not_accepted'));
        if(sink)return new Promise<Admission>(()=>{});
      }
      const turn = { tenantId, runtime, queuedAt: now(), seq: arrival?.seq ?? nextTurnSeq(), message };
      if (sink) {
        // Legacy replay receipts remove the old same-seq pending record.
        // A closed legacy sink must rebuild it after that deletion. Wired
        // hard custody already left durable upstream ownership untouched above.
        const legacyAcknowledged=!options.custody&&!!arrival;
        if(legacyAcknowledged)arrival!.accepted();
        try{sink(turn);}catch(error){
          // An upstream journal still owns an unacknowledged turn. Otherwise
          // retain its sole copy here so shutdown cannot report safe custody.
          return new Promise<Admission>((resolve,reject)=>{
            if(!arrival?.owned||legacyAcknowledged){
              const record:WaitingTurn={...turn,resolve,reject,arrival,originalReceipt:arrival?.accepted,
                accepted:legacyAcknowledged,recorded:false,unsecured:true,phase:'waiting',joins:[]};
              waiting.push(record);admissions.set(id(tenantId,record.seq),record);
            }
            reject(error);
          });
        }
        if(!legacyAcknowledged)arrival?.accepted(); return new Promise<Admission>(() => {});
      }
      return new Promise<Admission>((resolve, reject) => {
        const record: WaitingTurn = { ...turn, resolve, reject, arrival, originalReceipt: arrival?.accepted,
          accepted: false, recorded: false, phase: 'waiting', joins: [] };
        waiting.push(record); admissions.set(id(tenantId, record.seq), record);
        if (arrival?.recovery) bindRecovery(record, arrival.recovery);
        if (arrival?.recovery || switchBlocking() || resuming > 0 || heldForKey(tenantId) || options.custody) secure(record);
        else { record.accepted = true; record.originalReceipt?.(); }
      });
    },
    close(target) {
      sink = target; store?.close();
      let failed: unknown;
      const confirmed=prepareCustody(()=>{
        for (const turn of [...admissions.values()]) {
          if (turn.recorded || (!turn.accepted && turn.arrival?.owned)) continue;
          try { target(plain(turn)); turn.recorded = true; turn.unsecured = false; }
          catch (error) { turn.unsecured = true; failed = error; }
        }
        return [...admissions.values()].filter(turn=>turn.unsecured).length;
      });
      if(!confirmed){changed();throw failed??new Error('turn_custody_unconfirmed');}
      for (const entry of keys.values()) { if (entry.control) entry.control.active = false; if (entry.attempt) entry.attempt.active = false; entry.epoch.abort(); }
      for (const turn of [...admissions.values()]) if (!turn.unsecured) { forget(turn); if (turn.recovery) cancelTurn(turn, new Error('recovery_closed')); }
      changed();
      if (failed) throw failed;
    },
    status, runRecovery: driveRecovery, retryRecovery: driveRecovery, waitForRecovery, beginRecoveryControl, registerRecovery,
    switchBarrier: store,
    acquireSwitch(request) {
      if (!store) throw new Error('no switch barrier store');
      const revision=custodyRevision;
      const result = store.acquire(request); if (!result.ok) return result;
      if(revision===custodyRevision)prepareCustody();
      return custodyPrepared&&!status().unsecured ? result : { ok: false, error: 'pending_unsecured', status: store.status() };
    },
    renewSwitch(request){
      if(!store)throw new Error('no switch barrier store');
      const result=store.renew(request);if(!result.ok)return result;
      const confirmed=prepareCustody();
      return confirmed ? result : {ok:false,error:'pending_unsecured',status:store.status()};
    },
    startupResume() {
      resuming++;
      let started = false;
      return pass => {
        if (started) throw new Error('startup resume already started'); started = true;
        const run = (): void => {
          let result: void | Promise<unknown>;
          try { result = pass(); } catch (error) { result = Promise.reject(error); }
          Promise.resolve(result).then(settle, error => { console.error({ ts: new Date().toISOString(), level: 'error', module: 'maintenance-barrier', msg: 'startup resume pass failed', error: String(error) }); settle(); });
        };
        if (!blocking()) { run(); return 'now'; }
        let done = false; openListeners.push(() => { if (done) return; done = true; run(); }); return 'deferred';
      };
    },
    startupResumeByKey() {
      keyedRecoveryUsed = true; discovering++;
      let started = false, discoveryHeld = true;
      return discover => {
        if (started) throw new Error('startup recovery already registered'); started = true;
        // A failed discovery can be explicitly retried with this registrar.
        // Its original synchronous hold has already been balanced by finally.
        if (!discoveryHeld) { discovering++; discoveryHeld = true; }
        const register = (): void => {
          let registering = true;
          const planned: Array<{ key: string; operation: Operation; owner?: RecoveryOwner; resolve: () => void; reject: (error: unknown) => void }> = [];
          const fail = (key: string, error: unknown): void => {
            const entry = entryFor(key);
            if (entry.attempt) {
              entry.attempt.active = false; entry.attempt.cancel(new Error('recovery_registration_failed')); entry.attempt = undefined;
            }
            if (!entry.control?.active) entry.state = 'blocked';
            for (const task of planned) if (task.key === key) task.reject(error);
            started = false;
            console.error({ ts: new Date().toISOString(), level: 'error', module: 'maintenance-barrier',
              msg: 'startup recovery registration failed', tenantId: key, error: String(error) });
          };
          try {
            const result = discover((key, operation, owner) => {
              if (!registering) throw new Error('startup recovery registration has ended');
              const plan = new Promise<void>((resolve, reject) => { planned.push({ key, operation, owner, resolve, reject }); });
              // Discovery can throw before its channel reaches Promise.allSettled.
              // The returned promise still rejects for observers, without an unhandled rejection.
              void plan.catch(() => {});
              return plan;
            }) as unknown;
            if (result && typeof (result as Promise<unknown>).then === 'function') { void Promise.resolve(result).catch(() => {}); throw new Error('startup recovery registration must be synchronous'); }
            registering = false;
            const plans = new Map<string, Operation[]>();
            for (const task of planned) { const plan = plans.get(task.key) ?? []; plan.push(task.operation); plans.set(task.key, plan); }
            // One canonical function per key, with every ordered fresh-state phase.
            for (const [key, plan] of plans) {
              try {
                const owners = planned.filter(task => task.key === key && task.owner).map(task => task.owner!);
                const owner = owners[0] ?? processOwner;
                if (owners.some(value => value !== owner)) throw new Error('recovery_owner_conflict');
                registerRecovery(key, async ticket => {
                  for (const phase of plan) { if (!ticket.canSubmit()) throw new Error('recovery_cancelled'); await phase(ticket); }
                }, owner);
                const tasks = planned.filter(task => task.key === key);
                driveRecovery(key).then(() => { for (const task of tasks) task.resolve(); }, error => { for (const task of tasks) task.reject(error); });
              } catch (error) { fail(key, error); }
            }
          } catch (error) {
            registering = false; started = false;
            // Only keys whose identity has been registered can be isolated here.
            // Do not start a partial canonical plan after a discovery exception.
            for (const key of new Set(planned.map(task => task.key))) fail(key, error);
            if (!planned.length) console.error({ ts: new Date().toISOString(), level: 'error', module: 'maintenance-barrier',
              msg: 'startup recovery discovery failed', error: String(error) });
          } finally {
            registering = false; discoveryHeld = false;
            discovering--; changed(); drain();
          }
        };
        if (!blocking()) { register(); return 'now'; }
        let done = false; openListeners.push(() => { if (done) return; done = true; register(); }); return 'deferred';
      };
    },
    onOpen(listener) { openListeners.push(listener); },
  };
}
