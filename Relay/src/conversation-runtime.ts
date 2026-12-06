import {persistCustodyStrict,awaitRecoveryAdmission,replayPendingTurns} from './shutdown-interrupts.js';
import {TurnCustodyTransferred,type RuntimeKillOptions,type CustodyBatch,type CustodyIntent} from './turn-custody.js';
import { nextTurnSeq, type QueuedTurn, type MaintenanceBarrier } from './maintenance-barrier.js';
import { ccToolUses, publicWorkEvents, toolTurnEffect } from './work-process-events.js';
import { redactRuntimeDiagnostic } from './public-runtime-failure.js';
import { humanMessageProof, createCollaborationCapture, type CapturedAttempt, type CollaborationCapture } from './collaboration-capture.js';
import { isBoundConversationRuntime, runtimeAuthorityRef, usageRuntimeForConversation, type RuntimeUsageBinding } from './runtime-usage-binding.js';
import { EventEmitter } from 'node:events';
import {
  beginConversationEntry, endConversationEntry, failConversationEntry, forgetConversationEntries, startConversationEntry,
  type ConversationEntryHold,
} from './conversation-address.js';
import { randomUUID } from 'node:crypto';
import { resolvePulseRuntimePriority } from './codex-defaults.js';
import { RuntimeUsageSealError, type RuntimeUsageBaselineReadback, type RuntimeUsageSealReadback } from './runtime-usage-seal.js';
import type { CcUsageMeasurement } from './cc-usage-measurement.js';
import { isRuntimeNotificationTurnMessage, RUNTIME_NOTIFICATION_TURN_ORIGIN } from './runtime-background-work.js';
import { ContextRolloverHints, carriesRolloverHint, withRolloverHint, withoutRolloverHint } from './context-rollover-hint.js';
import { compactContinueTurn, compactTurn, compactTurnSession, isCompactContinueTurn, isCompactTurn, warnCompactContinueDropped,
  warnCompactDropped } from './cc-compact.js';
import { internalTurnRefused, settleInternalTurn, withoutInternalTurnFence } from './internal-turn-fence.js';
import type {
  AgentConfig,
  BusyProgressEvent,
  CCProcess,
  ContextSoftWarningEvent,
  ConversationModelRoute,
  ConversationRuntimeFallbackEvent,
  ConversationRuntimeId,
  ConversationTurnContext,
  CompactDoneEvent,
  CompactRequestEvent,
  ContextUsage,
  TurnArrival,
  TurnSubmitOptions,
  RecoveryControl,
  RecoveryTicket,
  RecoveryOwner,
  RecoveryTaskRunner,
  ConversationTurnEffect,
  Pool,
  ProcessState,
  ProcessStatusInfo,
  SessionEndReason,
  SpawnConfig,
  StreamJsonMessage,
  PoolExitMeta,
  TurnInputReceiver,
} from './types.js';

/** Percent string for UI. */
export function formatContextSoftWarningPercent(ratio: number): string {
  if (!Number.isFinite(ratio) || ratio <= 0) return '?';
  return `${Math.round(ratio * 100)}%`;
}

export type ConversationProcessState = ProcessState;

export interface ConversationAttachment {
  kind: 'image';
  path: string;
  mediaType?: string;
  cleanup?: boolean;
  cleanupRoot?: string;
}

export interface ConversationMessage {
  type: 'human';
  content: string | unknown[];
  attachments?: ConversationAttachment[];
}

export interface ConversationSpawnConfig extends SpawnConfig {
  runtime?: ConversationRuntimeId;
  conversationRuntimePreference?: ConversationRuntimeId[];
  codexThreadId?: string;
}

export interface ConversationProcess {
  ccAuthMode?: CCProcess['ccAuthMode'];
  /** Existing native conversation only; not WI execution admission. */
  conversationOnly?: boolean;
  /** Native tool guard verified, independently of lifecycle readiness. */
  conversationGuarded?: boolean;
  tenantId: string;
  runtime: ConversationRuntimeId;
  state: ConversationProcessState;
  sessionId: string;
  /** Digest of the usage authority actually injected into this live process. */
  usageBindingSha256?: string;
  /** Exact Host process admission; this does not reopen canonical usage. */
  measurementBaselineReference?:import('./canonical-measurement-baseline.js').CanonicalMeasurementBaselineReference;
  codexThreadId?: string;
  /** CC pool: the spawn instance (CCProcess.instance) a process-fenced turn names. */
  instance?: string;
  lastActivity: number;
  spawnedAt: number;
  restartCount: number;
  restartWindowStart: number;
  process?: CCProcess['process'];
}

export interface ConversationStatusInfo extends ProcessStatusInfo {
  runtime: ConversationRuntimeId;
}

export interface ConversationRuntimeAdapter {
  readonly id: ConversationRuntimeId;
  spawn(config: ConversationSpawnConfig): Promise<ConversationProcess>;
  send(tenantId: string, message: StreamJsonMessage, turn?: ConversationTurnContext): Promise<void>;
  /** True when the adapter calls `turn.arrival.accepted()` itself, as soon as
   *  the turn sits where its shutdown hands it over. Otherwise the manager
   *  calls it once `send` has resolved. */
  readonly admitsTurns?: boolean;
  /** True when the adapter applies `turn.prepareInput` itself, right before it
   *  writes a new turn to the runtime. */
  readonly preparesInput?: boolean;
  /** True when the adapter checks an internal delivery's target conversation where it takes the
   *  turn to start the model (internal-turn-fence.ts); for the others the manager checks once here. */
  readonly fencesInternalTurns?: boolean;
  /** Deliver a user correction into an already-running native turn. */
  steer?(tenantId: string, message: StreamJsonMessage): Promise<void>;
  /** Inject raw keystrokes into an interactive CC PTY (AskUserQuestion answers). */
  injectInput?(tenantId: string, text: string): Promise<void>;
  /** Cancel only the active turn while preserving the runtime session. */
  abortTurn?(tenantId: string): Promise<void>;
  /** Switch the active runtime's native model without discarding its session. */
  setModel?(tenantId: string, model: ConversationModelRoute): Promise<void>;
  /** List models that the active native runtime can actually use. */
  listModels?(tenantId: string): Promise<ConversationRuntimeModelOption[]>;
  /** Switch native reasoning level without discarding the session. */
  setThinkingLevel?(tenantId: string, level: import('./types.js').ConversationReasoningLevel): Promise<void>;
  /** List reasoning levels supported by the current native model. */
  listThinkingLevels?(tenantId: string): Promise<import('./types.js').ConversationReasoningLevel[]>;
  /** Attribute this live conversation's next turns to a WI (agy: no tools to declare one). */
  bindRuntimeUsage?(tenantId: string, binding: RuntimeUsageBinding): void;
  /** The WI binding the live conversation still carries; an adapter that takes bindings may withdraw one. */
  runtimeUsageBinding?(tenantId: string): RuntimeUsageBinding | undefined;
  /** Run runtime-native context compaction. */
  compact?(tenantId: string, customInstructions?: string): Promise<Record<string, unknown>>;
  /** Read runtime-native state for user-visible diagnostics. */
  getNativeState?(tenantId: string): Promise<Record<string, unknown>>;
  /** Read runtime-native session/context statistics. */
  getNativeSessionStats?(tenantId: string): Promise<Record<string, unknown>>;
  /** Persist the host-bound prospective baseline after SCL authority adoption. */
  activateRuntimeUsageBaseline?(tenantId: string): Promise<RuntimeUsageBaselineReadback>;
  /** Seal host-bound usage and return a digest-validated artifact readback. */
  sealRuntimeUsage?(tenantId: string): Promise<RuntimeUsageSealReadback>;
  prepareCustody?(tenantId?:string,intent?:CustodyIntent):CustodyBatch[];
  custodyKeys?():string[];
  releaseCustody?():void;
  kill(tenantId: string,options?:RuntimeKillOptions): Promise<void>;
  killAll(): Promise<void>;
  get(tenantId: string): ConversationProcess | undefined;
  getAll(): ConversationProcess[];
  getStatus(): ConversationStatusInfo[];
  setYoloMode?(tenantId: string, enabled: boolean): void;
  clearYoloMode?(tenantId: string): void;
  setYoloDefaultMode?(tenantId: string, enabled: boolean): void;
  getYoloOverrideMode?(tenantId: string): boolean | undefined;
  getYoloMode?(tenantId: string): boolean;
  on(event: 'turn-accepted', handler: (tenantId: string, meta?: import('./runtime-background-work.js').TurnAcceptedMeta) => void): void;
  on(event: 'response', handler: (tenantId: string, msg: StreamJsonMessage) => void): void;
  on(event: 'exit', handler: (tenantId: string, code: number | null, meta?: PoolExitMeta) => void): void;
  on(event: 'error', handler: (tenantId: string, error: Error) => void): void;
  on(event: 'turn-warning', handler: (tenantId: string, currentTurn: number, maxTurns: number) => void): void;
  on(event: 'session-end', handler: (tenantId: string, reason: SessionEndReason) => void): void;
  on(event: 'crash-retry', handler: (tenantId: string) => void): void;
  /** Native adapter restarted and replayed the active turn; a new provider attempt. */
  on(event: 'turn-replay', handler: (tenantId: string) => void): void;
  on(event: 'tool-files', handler: (tenantId: string, filePaths: string[], workspace: string) => void): void;
  on(event: 'busy-progress', handler: (tenantId: string, progress: BusyProgressEvent) => void): void;
  on(event: 'provider-fallback', handler: (tenantId: string, event: import('./types.js').ProviderFallbackEvent) => void): void;
  on(event: 'session-chain-recovery', handler: (tenantId: string, event: import('./types.js').SessionChainRecoveryEvent) => void): void;
  on(event: 'rate-limit-notice', handler: (tenantId: string, info: { retryCount: number; nextDelayMs: number }) => void): void;
  on(event: 'turn-effect', handler: (tenantId: string, effect: ConversationTurnEffect) => void): void;
  on(event: 'stream-delta', handler: (tenantId: string, delta: string, correlationId?: string) => void): void;
  on(event: 'native-trace', handler: (tenantId: string, trace: Record<string, unknown>) => void): void;
  /** CC print mode: the occupancy a turn attempt committed with its own successful result. */
  on(event: 'context-usage', handler: (tenantId: string, usage: ContextUsage) => void): void;
  /** CC print mode: an Agent's request_compact, confirmed by its turn's own successful result. */
  on(event: 'compact-request', handler: (tenantId: string, request: CompactRequestEvent) => void): void;
  /** CC print mode: the compaction a compact turn ran is done, confirmed by that turn's own successful result. */
  on(event: 'compact-done', handler: (tenantId: string, done: CompactDoneEvent) => void): void;
  emitShutdown(): Set<string>;
  /** Drain busy sessions until all transition out of busy state, or timeout.
   *  Returns the set of tenantIds still busy at timeout. Optional — adapters
   *  that don't track busy state (e.g. codex) may return immediately. */
  drainBusySessions?(timeoutMs: number): Promise<Set<string>>;
  dispose(): void;
}

export interface ConversationRuntimeManager extends Omit<ConversationRuntimeAdapter, 'send'> {
  register(adapter: ConversationRuntimeAdapter): void;
  send(tenantId: string, message: StreamJsonMessage, options?: TurnSubmitOptions): Promise<void>;
  sendIdempotent(tenantId: string, message: StreamJsonMessage, idempotencyKey: string, options?: TurnSubmitOptions): Promise<void>;
  waitForRecovery(poolKey: string, ticket?: RecoveryTicket): Promise<void>;
  beginRecoveryControl(poolKey: string,intent?:CustodyIntent): RecoveryControl;
  prepareMaintenance():void;
  maintenanceUnsecured():number;
  releaseMaintenance():void;
  prepareShutdown():void;
  runRecovery(poolKey: string): Promise<void>;
  registerRecovery(poolKey: string, operation: Parameters<RecoveryTaskRunner>[1], owner: RecoveryOwner): void;
  retryRecovery(poolKey: string): Promise<void>;
  abortTurn(tenantId: string): Promise<void>;
  setModel(tenantId: string, model: ConversationModelRoute): Promise<void>;
  listModels(tenantId: string): Promise<ConversationRuntimeModelOption[]>;
  setThinkingLevel(tenantId: string, level: import('./types.js').ConversationReasoningLevel): Promise<void>;
  listThinkingLevels(tenantId: string): Promise<import('./types.js').ConversationReasoningLevel[]>;
  bindRuntimeUsage(tenantId: string, binding: RuntimeUsageBinding): void;
  compact(tenantId: string, customInstructions?: string): Promise<Record<string, unknown>>;
  getNativeState(tenantId: string): Promise<Record<string, unknown>>;
  getNativeSessionStats(tenantId: string): Promise<Record<string, unknown>>;
  activateRuntimeUsageBaseline(tenantId: string): Promise<RuntimeUsageBaselineReadback>;
  sealRuntimeUsage(tenantId: string): Promise<RuntimeUsageSealReadback>;
  resolveRuntime(config: Pick<AgentConfig, 'runtime' | 'conversationRuntime'>): ConversationRuntimeId;
  resolveRuntimePreference(config: Pick<AgentConfig, 'runtime' | 'conversationRuntimePreference' | 'conversationRuntime'>): ConversationRuntimeId[];
  onRuntimeFallback(handler: (event: ConversationRuntimeFallbackEvent) => void): void;
  onContextSoftWarning(handler: (event: ContextSoftWarningEvent) => void): void;
}

export interface ConversationRuntimeModelOption {
  provider: string;
  model: string;
  displayName: string;
}

export function resolveConversationRuntimeId(
  config: Pick<AgentConfig, 'runtime' | 'conversationRuntime'>,
): ConversationRuntimeId {
  return config.conversationRuntime?.runtime ?? config.runtime ?? resolvePulseRuntimePriority()[0];
}

export function resolveConversationRuntimePreference(
  config: Pick<AgentConfig, 'runtime' | 'conversationRuntimePreference' | 'conversationRuntime'>,
): ConversationRuntimeId[] {
  const requested = config.conversationRuntime
    ? [config.conversationRuntime.runtime]
    : config.conversationRuntimePreference?.length
    ? config.conversationRuntimePreference
    : [resolveConversationRuntimeId(config)];
  // cc-sdk is a first-class conversation runtime alongside cc/codex; keep it in
  // the preference list so agents configured with `runtime: "cc-sdk"` route to
  // the SDK adapter instead of falling back to legacy cc.
  const preference = requested.filter(
    (runtime): runtime is ConversationRuntimeId => runtime === 'cc' || runtime === 'codex' || runtime === 'cc-sdk'
      || runtime === 'pi' || runtime === 'agy',
  );
  const deduped = [...new Set(preference.length ? preference : [resolveConversationRuntimeId(config)])];
  if (deduped.includes('pi') && (deduped.length !== 1 || deduped[0] !== 'pi')) {
    throw new Error('Pi runtime is opt-in only and cannot participate in automatic runtime fallback');
  }
  // agy 出口失败须明确报错，不得被自动切到别的运行时（即别的出口）掩盖。
  if (deduped.includes('agy') && (deduped.length !== 1 || deduped[0] !== 'agy')) {
    throw new Error('agy runtime is opt-in only and cannot participate in automatic runtime fallback');
  }
  return deduped;
}

function inferTurnEffect(msg: StreamJsonMessage): ConversationTurnEffect | undefined {
  const tools = ccToolUses(msg);
  if (tools.length === 0) return undefined;
  return tools.every((tool) => toolTurnEffect(tool.name) === 'read-only-effect')
    ? 'read-only-effect'
    : 'side-effect-observed';
}

function sanitizeRuntimeError(error: unknown): string {
  return redactRuntimeDiagnostic(error instanceof Error ? error.message : String(error));
}

function fromCcProcess(process: CCProcess, runtime: ConversationRuntimeId = 'cc'): ConversationProcess {
  return { ...process, runtime };
}

function fromStatusInfo(status: ProcessStatusInfo, runtime: ConversationRuntimeId): ConversationStatusInfo {
  return { ...status, runtime };
}

export function createPoolConversationAdapter(
  pool: Pool,
  options: { usageMeasurement?: CcUsageMeasurement } = {},
): ConversationRuntimeAdapter {
  // CC 的有界用量只在 settled 边界由 Host 读取 transcript；运行中拒绝，避免切开同一请求。
  function measurementContext(tenantId: string) {
    const process = pool.get(tenantId);
    if (!process || process.state === 'dead') {
      throw new RuntimeUsageSealError('measurement_authority_unavailable', 'CC runtime is not live');
    }
    if (process.state === 'busy' || process.state === 'starting') {
      throw new RuntimeUsageSealError('not_settled', 'CC usage cannot be measured during a runtime turn', true);
    }
    const context = pool.usageMeasurementContext?.(tenantId);
    if (!context || !options.usageMeasurement) {
      throw new RuntimeUsageSealError('measurement_authority_unavailable', 'CC usage measurement is unavailable');
    }
    return { context, measurement: options.usageMeasurement };
  }
  return {
    id: 'cc',
    async spawn(config: ConversationSpawnConfig): Promise<ConversationProcess> {
      const process = await pool.spawn(config);
      return fromCcProcess(process, 'cc');
    },
    async activateRuntimeUsageBaseline(tenantId: string): Promise<RuntimeUsageBaselineReadback> {
      const { context, measurement } = measurementContext(tenantId);
      return measurement.activateBaseline(context);
    },
    async sealRuntimeUsage(tenantId: string): Promise<RuntimeUsageSealReadback> {
      const { context, measurement } = measurementContext(tenantId);
      return measurement.seal(context);
    },
    send: pool.send,
    admitsTurns: pool.admitsTurns === true,
    preparesInput: pool.preparesInput === true,
    fencesInternalTurns: pool.fencesInternalTurns === true,
    injectInput: pool.injectInput,
    prepareCustody:pool.prepareCustody,
    custodyKeys:pool.custodyKeys,
    releaseCustody:pool.releaseCustody,
    kill: pool.kill,
    killAll: pool.killAll,
    get(tenantId: string): ConversationProcess | undefined {
      const process = pool.get(tenantId);
      return process ? fromCcProcess(process, 'cc') : undefined;
    },
    getAll(): ConversationProcess[] {
      return pool.getAll().map((process) => fromCcProcess(process, 'cc'));
    },
    getStatus(): ConversationStatusInfo[] {
      return pool.getStatus().map((status) => fromStatusInfo(status, 'cc'));
    },
    on: pool.on,
    emitShutdown: pool.emitShutdown,
    drainBusySessions: pool.drainBusySessions,
    dispose: pool.dispose,
  };
}

export function createConversationRuntimeManager(options: {
  /** Return manager-owned, unadmitted fallback turns to the existing pending list before control/shutdown. */
  stateManager?:import('./types.js').StateManager;
  retainQueuedTurns?: (turns:QueuedTurn[])=>void;
  collaborationCapture?: CollaborationCapture; env?: NodeJS.ProcessEnv; resolveMeteringAgent?: (poolKey: string) => string | undefined;
  /** Host readback includes committed native requests not yet adopted into session flags. */
  nativeRecoveryPending?: (poolKey: string) => boolean;
  /** Deployment maintenance barrier: new turns wait while it is held. */
  barrier?: Pick<MaintenanceBarrier, 'admit'> & Partial<Pick<MaintenanceBarrier, 'waitForRecovery' | 'beginRecoveryControl' | 'runRecovery' | 'retryRecovery' | 'registerRecovery'>> } = {}): ConversationRuntimeManager {
  const capture = options.collaborationCapture ?? createCollaborationCapture(
    (options.env ?? process.env)['PULSE_COMPUTECOST_RECEIPT_DIR'],
    {onError:()=>console.warn('ComputeCost execution evidence write failed')});
  const adapters = new Map<ConversationRuntimeId, ConversationRuntimeAdapter>();
  const tenantRuntime = new Map<string, ConversationRuntimeId>();
  const tenantConfig = new Map<string, ConversationSpawnConfig>();
  type CustodyPause={confirmed:boolean;promise:Promise<void>;release():void;baseline?:Partial<import('./types.js').PersistedSession>;sessionId?:string;binding?:CustodyBatch['binding'];publication?:ConversationSpawnConfig['adoptionFence'];runtime?:ConversationRuntimeId;hadInFlight?:boolean;head?:ActiveTurn};
  type AdoptionEpoch=AbortController&{custody?:CustodyPause};
  const adoptionEpochs = new Map<string, AdoptionEpoch>();
  let custodyFrozen=false,shutdownPrepared=false;
  function pauseCustody(key:string):CustodyPause{
    const epoch=adoptionEpoch(key);if(epoch.custody)return epoch.custody;
    let release!:()=>void;const promise=new Promise<void>(resolve=>{release=resolve;});
    return epoch.custody={confirmed:false,promise,release};
  }
  function finishCustody(key:string,expected?:CustodyPause):void{
    const epoch=adoptionEpochs.get(key);if(!epoch?.custody||(expected&&epoch.custody!==expected))return;
    epoch.custody.release();epoch.custody=undefined;
  }
  const adoptionControls = new Map<string, RecoveryControl>();
  function adoptionEpoch(poolKey: string): AdoptionEpoch {
    let epoch = adoptionEpochs.get(poolKey);
    if (!epoch) { epoch = new AbortController(); adoptionEpochs.set(poolKey, epoch); }
    return epoch;
  }
  function invalidateAdoptions(poolKey?: string): void {
    if (poolKey !== undefined) { const old=adoptionEpochs.get(poolKey);old?.custody?.release();old?.abort();adoptionEpochs.set(poolKey,new AbortController());return; }
    for (const epoch of adoptionEpochs.values()) epoch.abort();
    adoptionEpochs.clear();
  }
  const emitter = new EventEmitter();
  emitter.setMaxListeners(0);

  type ActiveTurn = {
    receipt?: CapturedAttempt;
    receiptConfig?: ConversationSpawnConfig;
    message: StreamJsonMessage;
    sawResponse: boolean;
    completed?: boolean;
    fallbackInProgress: boolean;
    recoveryRequiredEmitted: boolean;
    attemptedFallbacks: Set<ConversationRuntimeId>;
    context: ConversationTurnContext;
  };
  const activeTurns = new Map<string, ActiveTurn[]>();
  // Explicit Host attempt refs retain late-settlement routing without allowing
  // a shared native session to poison later turns.
  // Late provider settlements are retained for a bounded 5 minute/128 attempt
  // window. Once reclaimed, an arriving opaque ref becomes an explicit gap.
  const attemptsByRef = new Map<string, {attempt: CapturedAttempt; tenantId: string; timer: ReturnType<typeof setTimeout>}>();
  const LATE_ATTEMPT_LIMIT = 128;
  const LATE_ATTEMPT_WINDOW_MS = 5 * 60_000;
  function rememberAttempt(tenantId: string, attempt: CapturedAttempt): void {
    const old = attemptsByRef.get(attempt.ref); if (old) clearTimeout(old.timer);
    while (attemptsByRef.size >= LATE_ATTEMPT_LIMIT) {
      const ref = attemptsByRef.keys().next().value as string | undefined;
      if (!ref) break;
      const evicted = attemptsByRef.get(ref); if (evicted) clearTimeout(evicted.timer);
      attemptsByRef.delete(ref);
    }
    const timer = setTimeout(() => {
      if (attemptsByRef.get(attempt.ref)?.attempt === attempt) attemptsByRef.delete(attempt.ref);
    }, LATE_ATTEMPT_WINDOW_MS);
    timer.unref?.();
    attemptsByRef.set(attempt.ref, {attempt, tenantId, timer});
  }
  function clearAttempts(): void {
    for (const entry of attemptsByRef.values()) clearTimeout(entry.timer);
    attemptsByRef.clear();
  }
  // A runtime-notification turn (background work completing) is no Relay
  // turn, but its usage is the same session's work. It gets its own attempt
  // whose parent is the latest Relay-dispatched attempt of that session, so
  // the executor and its human dispatch stay declared by the Host. The turn
  // starts at its first frame: the runtime announces it only once it has text,
  // and a silent turn is never announced.
  const dispatchedTurns = new Map<string, {runtime: ConversationRuntimeAdapter['id']; config: ConversationSpawnConfig | undefined; ref: string}>();
  const notificationAttempts = new Map<string, CapturedAttempt>();
  function beginNotificationAttempt(tenantId: string, runtime: ConversationRuntimeAdapter['id']): CapturedAttempt | undefined {
    const previous = notificationAttempts.get(tenantId);
    if (previous) capture?.finish(previous, 'completed');
    notificationAttempts.delete(tenantId);
    const dispatched = dispatchedTurns.get(tenantId);
    if (!capture || !dispatched || dispatched.runtime !== runtime) return undefined;
    const attempt = capture.begin(runtime, dispatched.config, 'runtime-notification', dispatched.ref);
    notificationAttempts.set(tenantId, attempt);
    rememberAttempt(tenantId, attempt);
    return attempt;
  }
  // Codex emits a factual failed result before its process error. That error
  // belongs to the just-settled child, never to the next queued turn.
  const terminalResultErrors = new Set<string>();

  // Context facts per (tenant, native session); a session's turns may carry a
  // rollover hint. Compaction counts are kept per native session across
  // restarts. Facts belong to the session of the process that produced them:
  // a CC record names its session_id; otherwise the session the emitting
  // process was started with, which the pool replaces with a fresh UUID on a
  // provider fallback or a stale or broken transcript. Hints belong to the
  // session of the process that receives the input (TurnInputReceiver).
  const rolloverHints = new ContextRolloverHints();
  // What CC's init named for the process started with `spawned`, if it differs.
  const nativeSessions = new Map<string, {spawned: string; native: string}>();
  const nativeOf = (tenantId: string, spawned: string | undefined): string | undefined => {
    const seen = nativeSessions.get(tenantId);
    return spawned && seen?.spawned === spawned ? seen.native : spawned;
  };
  const runningSession = (tenantId: string, adapter?: ConversationRuntimeAdapter): string | undefined => {
    const runtime = adapter?.id ?? tenantRuntime.get(tenantId);
    return (runtime ? adapters.get(runtime)?.get(tenantId)?.sessionId : undefined) || tenantConfig.get(tenantId)?.sessionId;
  };
  const hintWi = (tenantId: string): string | undefined => {
    const config = tenantConfig.get(tenantId);
    return config?.computeCostBinding?.work_item_id ?? config?.meteringWorkItemId;
  };
  /** The turn's input opened by the hint its receiving session calls for, and by no hint of another session.
   *  The rollover hint wins; the occupancy line only where `occupancy` (CC print mode), naming
   *  request_compact only where the receiving process registered it (`compactEntry`). */
  const hintedInput = (tenantId: string, input: StreamJsonMessage, session: string | undefined,
    occupancy = false, compactEntry = false): StreamJsonMessage => {
    const hint = rolloverHints.take(tenantId, session)
      ?? (occupancy ? rolloverHints.occupancyHint(tenantId, session, compactEntry) : undefined);
    return hint ? withRolloverHint(input, hint) : withoutRolloverHint(input);
  };
  /** One turn's preparation: decided for each receiving session, kept as written when replayed into the same one. */
  const hintPreparer = (tenantId: string) => {
    let preparedFor: string | undefined;
    return (input: StreamJsonMessage, receiver: TurnInputReceiver): StreamJsonMessage => {
      const session = nativeOf(tenantId, receiver.sessionId);
      const receiving = JSON.stringify([session ?? null, receiver.compactEntry === true]);
      if (preparedFor !== undefined && preparedFor === receiving) return input;
      preparedFor = receiving;
      // Interactive CC reports no compaction boundaries to Relay: no hint there.
      return receiver.mode === 'interactive' ? withoutRolloverHint(input)
        : hintedInput(tenantId, input, session, true, receiver.compactEntry === true);
    };
  };

  function adapterFor(runtime: ConversationRuntimeId): ConversationRuntimeAdapter {
    const adapter = adapters.get(runtime);
    if (!adapter) {
      throw new Error(`Conversation runtime adapter not registered: ${runtime}`);
    }
    return adapter;
  }

  function adapterForTenant(tenantId: string): ConversationRuntimeAdapter {
    const runtime = tenantRuntime.get(tenantId);
    if (runtime) return adapterFor(runtime);

    for (const adapter of adapters.values()) {
      if (adapter.get(tenantId)) {
        tenantRuntime.set(tenantId, adapter.id);
        return adapter;
      }
    }

    throw new Error(`No conversation runtime process for tenant ${tenantId}`);
  }

  /** The entry each started run holds (conversation-address), released only by that run. */
  const runEntries = new Map<string, ConversationEntryHold>();
  function releaseRunEntry(tenantId: string, hold: ConversationEntryHold | undefined): void {
    if (hold && runEntries.get(tenantId) === hold) runEntries.delete(tenantId);
    endConversationEntry(tenantId, hold);
  }

  function isActiveAdapterEvent(adapter: ConversationRuntimeAdapter, tenantId: string): boolean {
    const runtime = tenantRuntime.get(tenantId);
    return !runtime || runtime === adapter.id;
  }

  function nextRuntimeForTenant(tenantId: string, currentRuntime: ConversationRuntimeId): ConversationRuntimeId | undefined {
    const config = tenantConfig.get(tenantId);
    if (!config) return undefined;
    const preference = resolveConversationRuntimePreference(config);
    const currentIndex = preference.indexOf(currentRuntime);
    if (currentIndex < 0) return undefined;
    for (const runtime of preference.slice(currentIndex + 1)) {
      if (adapters.has(runtime)) return runtime;
    }
    return undefined;
  }

  /** 用量绑定只属于签发它的运行时；回退到其他运行时时不携带，避免 spawn 拒绝或错计。 */
  function usageBindingForRuntime(config: ConversationSpawnConfig, runtime: ConversationRuntimeId)
    : Partial<Pick<ConversationSpawnConfig, 'computeCostBinding' | 'measurementBaselineReference'>> {
    const bindingRuntime = config.computeCostBinding?.runtime;
    if (!bindingRuntime || (isBoundConversationRuntime(runtime) && usageRuntimeForConversation(runtime) === bindingRuntime)) {
      return {};
    }
    console.warn(JSON.stringify({ level: 'warn', msg: 'Runtime usage binding dropped for fallback runtime',
      tenantId: config.tenantId, bindingRuntime, runtime }));
    return { computeCostBinding: undefined, measurementBaselineReference: undefined };
  }

  type FallbackOperation={active:boolean;pending:Set<ActiveTurn>;promise:Promise<boolean>;released:Promise<void>;release():void;isCurrent():boolean};
  const activeFallbacks=new Map<string,FallbackOperation>();
  function prepareOwners(key?:string,intent:CustodyIntent='cancel'):void{
    const batches=[...adapters.values()].flatMap(adapter=>adapter.prepareCustody?.(key,intent)??[]);
    const unsupported=[...adapters.values()].filter(adapter=>!adapter.prepareCustody).flatMap(adapter=>adapter.getAll()).filter(proc=>key===undefined||proc.tenantId===key);
    for(const proc of unsupported){pauseCustody(proc.tenantId).confirmed=false;}
    if(unsupported.length)throw new Error('runtime_custody_unsupported');
    for(const [tenantId,operation] of activeFallbacks){
      if(key!==undefined&&key!==tenantId)continue;
      if(!operation.pending.size)continue;
      operation.active=false; // frozen, still the owner if strict confirmation fails
      const owned=[...operation.pending];
      batches.push({tenantId,runtime:tenantRuntime.get(tenantId)??'cc',turns:owned.map(turn=>({message:turn.message,
        seq:turn.context.arrival!.seq,queuedAt:Date.now(),turn:turn.context})),
        commit(){for(const turn of owned)operation.pending.delete(turn);if(!operation.pending.size){operation.release();if(activeFallbacks.get(tenantId)===operation)activeFallbacks.delete(tenantId);}}});
    }
    const affected=new Set(batches.filter(batch=>batch.turns.length||batch.interruption).map(batch=>batch.tenantId));
    if(key!==undefined&&adoptionEpochs.get(key)?.custody)affected.add(key);
    for(const tenantId of affected){
      const paused=pauseCustody(tenantId);paused.confirmed=false;
      paused.binding??=batches.find(batch=>batch.tenantId===tenantId&&batch.runtime===tenantRuntime.get(tenantId))?.binding;
      paused.publication??=tenantConfig.get(tenantId)?.adoptionFence;paused.runtime??=tenantRuntime.get(tenantId);
      if(paused.hadInFlight===undefined){paused.hadInFlight=batches.some(batch=>batch.tenantId===tenantId&&batch.interruption);if(paused.hadInFlight)paused.head=activeTurns.get(tenantId)?.[0];}
      if(custodyFrozen&&!paused.baseline&&options.stateManager){const saved=options.stateManager.getSession(tenantId);if(saved){paused.sessionId=saved.sessionId;paused.baseline={wasBusyAtShutdown:saved.wasBusyAtShutdown,interruptedUserMessage:saved.interruptedUserMessage,shutdownInterruptedAt:saved.shutdownInterruptedAt};}}
    }
    const writable=batches.filter(batch=>batch.turns.length||batch.interruption);
    let restoredInterruption=false;
    if(options.stateManager)for(const [tenantId,epoch] of adoptionEpochs){
      if(key!==undefined&&key!==tenantId)continue;
      const paused=epoch.custody,session=options.stateManager.getSession(tenantId);
      if(paused?.baseline&&session?.sessionId===paused.sessionId&&((intent==='cancel'&&!custodyFrozen)||!batches.some(batch=>batch.tenantId===tenantId&&batch.interruption))){
        options.stateManager.updateSession(tenantId,paused.baseline);restoredInterruption=true;
      }
    }
    if(writable.length||restoredInterruption){
      if(options.stateManager)persistCustodyStrict(options.stateManager,writable);
      else if(options.retainQueuedTurns){
        const rows=writable.flatMap(batch=>batch.turns.map(turn=>({tenantId:batch.tenantId,runtime:batch.runtime,...turn})));
        const result=options.retainQueuedTurns(rows) as unknown;
        if(result&&typeof (result as Promise<unknown>).then==='function'){void Promise.resolve(result).catch(()=>{});throw new Error('fallback_retention_must_be_synchronous');}
        for(const batch of writable)if(batch.interruption)batch.confirm?.();
      }else for(const batch of writable){if(!batch.confirm)throw new Error('custody_persistence_unavailable');batch.confirm();}
    }
    for(const batch of batches)batch.commit('durable-pending');
    for(const tenantId of affected)pauseCustody(tenantId).confirmed=true;
  }
  function missingCustodyPlan(key: string): Parameters<MaintenanceBarrier['retryRecovery']>[1] {
    const epoch = adoptionEpochs.get(key), paused = epoch?.custody, state = options.stateManager;
    if (!epoch || !paused?.confirmed || !state) return undefined;
    return async ticket => {
      const binding = paused.binding;
      const epochCurrent = () => !epoch.signal.aborted && adoptionEpochs.get(key) === epoch;
      const publicationCurrent = () => tenantConfig.get(key)?.adoptionFence === paused.publication
        && tenantRuntime.get(key) === paused.runtime;
      const nativePending = () => {
        const current = state.getSession(key);
        return !!(current?.pendingNativeRollover || current?.pendingWiSwitch
          || !options.nativeRecoveryPending || options.nativeRecoveryPending(key));
      };
      const recovery: RecoveryTicket = { ...ticket,
        canSubmit: () => ticket.canSubmit() && epochCurrent() && publicationCurrent() && !!binding?.isCurrent() && !nativePending(),
      };
      const check = (received = false) => {
        const completedByReceipt = received && !epoch.custody && !state.getSession(key)?.pendingMaintenanceTurns?.length;
        if (!epochCurrent() || (!completedByReceipt && epoch.custody !== paused) || !paused.confirmed
          || !recovery.canSubmit()) throw new Error('recovery_cancelled');
      };
      const session = state.getSession(key), config = tenantConfig.get(key), proc = manager.get(key);
      if (!session || !config || !binding || !publicationCurrent() || !epochCurrent()) throw new Error('custody_recovery_session_changed');
      if (nativePending()) throw new Error('custody_recovery_requires_canonical');
      if (session.sessionId !== binding.sessionId()) throw new Error('custody_recovery_session_changed');
      check();
      if (proc && proc.state !== 'dead') {
        // SDK init may update this original owner's native id in place.
        if (proc.sessionId !== binding.sessionId()) throw new Error('custody_recovery_session_changed');
      } else {
        // A completed print-mode child can exit while held. Resume only its
        // original pool publication, without creating a new manager publication.
        if (paused.runtime !== 'cc' || (paused.hadInFlight && !paused.head?.completed))
          throw new Error('custody_recovery_requires_canonical');
        const spawned = await adapterFor('cc').spawn({ ...config, sessionId: session.sessionId, recoveryTicket: recovery, resume: true });
        check();
        if (!spawned.process || manager.get(key)?.process !== spawned.process) throw new Error('recovery_cancelled');
      }
      await replayPendingTurns(state, key, (message, submit) => {
        check();
        let received = false;
        // Until the actual receipt, late admission must still own this publication.
        // Afterwards the runtime's queue owns the turn under the conversation epoch.
        const admission: RecoveryTicket = { ...recovery, isCurrent: () => recovery.isCurrent() && (received || recovery.canSubmit()) };
        return manager.send(key, message, { ...submit, recovery: admission, onAccepted: () => {
          received = true; submit.onAccepted?.();
        } });
      }, recovery);
      check(true);
    };
  }
  function returnFallbackCustody(tenantId:string):void{prepareOwners(tenantId,'cancel');}
  function fallbackActiveTurn(adapter:ConversationRuntimeAdapter,tenantId:string,error:Error):Promise<boolean>{
    if(custodyFrozen)return Promise.resolve(true);
    const existing=activeFallbacks.get(tenantId);if(existing&&(existing.isCurrent()||existing.pending.size))return existing.promise;
    const fence=tenantConfig.get(tenantId)?.adoptionFence;
    let release!:()=>void;const released=new Promise<void>(resolve=>{release=resolve;});
    const operation:FallbackOperation={active:true,pending:new Set(),promise:Promise.resolve(true),released,release,
      isCurrent:()=>operation.active&&(!fence||fence.isCurrent())};
    activeFallbacks.set(tenantId,operation);
    operation.promise=performFallback(adapter,tenantId,error,operation).finally(()=>{
      operation.active=false;
      if(operation.pending.size===0){operation.release();if(activeFallbacks.get(tenantId)===operation)activeFallbacks.delete(tenantId);}
    });
    return operation.promise;
  }

  async function performFallback(
    adapter: ConversationRuntimeAdapter,
    tenantId: string,
    error: Error,
    operation:FallbackOperation,
  ): Promise<boolean> {
    const queuedTurns = activeTurns.get(tenantId);
    const turn = queuedTurns?.[0];
    const currentRuntime = tenantRuntime.get(tenantId) ?? adapter.id;
    const config = tenantConfig.get(tenantId);
    const nextRuntime = nextRuntimeForTenant(tenantId, currentRuntime);
    if (!turn || turn.fallbackInProgress || !config) {
      return false;
    }
    if (turn.context.effect === 'side-effect-observed') {
      if (!turn.recoveryRequiredEmitted) {
        turn.recoveryRequiredEmitted = true;
        emitter.emit('session-end', tenantId, {
          type: 'runtime-recovery-required',
          correlationId: turn.context.correlationId,
          runtime: currentRuntime,
          effect: turn.context.effect,
          reason: sanitizeRuntimeError(error),
        } satisfies SessionEndReason);
      }
      return true;
    }
    if (turn.sawResponse || !nextRuntime || turn.attemptedFallbacks.has(nextRuntime)) {
      return false;
    }

    let detached: CustodyBatch[];
    try { detached=adapter.prepareCustody?.(tenantId,'cancel')??[]; }
    catch { return false; } // No handoff happened: preserve the source owner and forward its failure.
    const rows=detached.flatMap(batch=>batch.turns);
    const snapshot:ActiveTurn[]=[turn];
    for(const row of rows){
      if(snapshot.some(item=>item.context.arrival?.seq===row.seq))continue;
      const tracked=queuedTurns?.find(item=>item.context===row.turn||item.context.arrival?.seq===row.seq);
      if(tracked)snapshot.push({...tracked,message:row.message,context:row.turn??tracked.context});
      else if(row.turn)snapshot.push({message:row.message,context:row.turn,sawResponse:false,fallbackInProgress:false,recoveryRequiredEmitted:false,attemptedFallbacks:new Set()});
    }
    if(!adapter.prepareCustody)for(const tracked of queuedTurns??[])if(!snapshot.includes(tracked))snapshot.push(tracked);
    operation.pending=new Set(snapshot);
    for(const batch of detached)batch.commit('fallback-runtime');
    turn.fallbackInProgress = true;
    turn.attemptedFallbacks.add(nextRuntime);
    // Collect previous session info for fallback context injection.
    const previousProc = adapter.get(tenantId);
    const fallbackReason = sanitizeRuntimeError(error);
    try {
      try {
        await adapter.kill(tenantId,{queueDisposition:'transfer'});
      } catch {
        // The adapter may already have exited after emitting the error.
      }
      if(!operation.isCurrent())return true;
      // Build fallback context so the new session knows why it was created.
      const fallbackContext = previousProc ? {
        previousSessionJsonlPath: `session-id:${previousProc.sessionId}`,
        previousRuntime: currentRuntime,
        reason: fallbackReason,
      } satisfies import('./types.js').FallbackContext : undefined;
      await adapterFor(nextRuntime).spawn({
        ...config,
        ...usageBindingForRuntime(config, nextRuntime),
        runtime: nextRuntime,
        fallbackContext,
      });
      if(!operation.isCurrent())return true;
      tenantRuntime.set(tenantId, nextRuntime);
      emitter.emit('runtime-fallback', {
        tenantId,
        from: currentRuntime,
        to: nextRuntime,
        reason: sanitizeRuntimeError(error),
        attemptIndex: resolveConversationRuntimePreference(config).indexOf(nextRuntime),
        correlationId: turn.context.correlationId,
        idempotencyKey: turn.context.idempotencyKey,
        effect: turn.context.effect,
      } satisfies ConversationRuntimeFallbackEvent);
      // Existing adapters queue turns in submission order. Killing the failed
      // adapter drops that queue, so replay the accepted head and its still-
      // pending tail with their original identities on the replacement.
      const replacement = adapterFor(nextRuntime);
      for (const queuedTurn of snapshot) {
        if(!operation.isCurrent())return true;
        if (queuedTurn.receipt) {
          capture?.finish(queuedTurn.receipt, 'failed');
          rememberAttempt(tenantId, queuedTurn.receipt);
        }
        // An internal delivery follows the fallback only into the conversation it was routed to;
        // the replacement session is another one unless the routing names it.
        if (internalTurnRefused(queuedTurn.message, replacement.get(tenantId))) {
          settleInternalTurn(queuedTurn.message, 'refused');
          if (isCompactTurn(queuedTurn.message)) warnCompactDropped(tenantId, compactTurnSession(queuedTurn.message), 'session_or_process_changed');
          else if (isCompactContinueTurn(queuedTurn.message)) warnCompactContinueDropped(tenantId, queuedTurn.message, 'session_or_process_changed');
          operation.pending.delete(queuedTurn);if(operation.pending.size===0)operation.release();
          const index = queuedTurns?.indexOf(queuedTurn) ?? -1;
          if (index >= 0) queuedTurns!.splice(index, 1);
          if (queuedTurns?.length === 0) activeTurns.delete(tenantId);
          continue;
        }
        if (!replacement.fencesInternalTurns) {
          settleInternalTurn(queuedTurn.message, 'consumed');
          queuedTurn.message = withoutInternalTurnFence(queuedTurn.message);
        }
        queuedTurn.receipt = capture?.begin(nextRuntime, queuedTurn.receiptConfig ?? config, queuedTurn.context.correlationId,
          queuedTurn.receipt?.ref);
        queuedTurn.context.hostAttemptRef = queuedTurn.receipt?.ref;
        if (queuedTurn.receipt) { rememberAttempt(tenantId, queuedTurn.receipt); capture?.linkHuman(queuedTurn.receipt, humanMessageProof(queuedTurn.message)); }
        const arrival=queuedTurn.context.arrival;
        await awaitRecoveryAdmission(async submit=>{
          queuedTurn.context.arrival=arrival?{...arrival,accepted:()=>submit.onAccepted?.()}:undefined;
          await replacement.send(tenantId,queuedTurn.message,queuedTurn.context);
          if(!replacement.admitsTurns)submit.onAccepted?.();
        },{seq:arrival?.seq,recovery:arrival?.recovery},()=>{if(!operation.isCurrent())throw new Error('fallback_cancelled');operation.pending.delete(queuedTurn);if(operation.pending.size===0)operation.release();arrival?.accepted();});
      }
      return true;
    } catch (fallbackError) {
      if(!operation.isCurrent())return true;
      emitter.emit('error', tenantId, fallbackError instanceof Error ? fallbackError : new Error(String(fallbackError)));
      return true;
    } finally {
      turn.fallbackInProgress = false;
    }
  }

  function relayEvents(adapter: ConversationRuntimeAdapter): void {
    adapter.on('turn-accepted', (tenantId, meta) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      // A runtime-notification turn is not a Relay turn; queued turns do not own it.
      if (meta?.origin === RUNTIME_NOTIFICATION_TURN_ORIGIN) {
        if (!notificationAttempts.has(tenantId)) beginNotificationAttempt(tenantId, adapter.id);
        emitter.emit('turn-accepted', tenantId, meta);
        return;
      }
      if (activeTurns.get(tenantId)?.[0]?.context.deliveryVisibility === 'control') return;
      emitter.emit('turn-accepted', tenantId);
    });
    adapter.on('response', (tenantId, msg) => {
      const adapterActive = isActiveAdapterEvent(adapter, tenantId);
      // Output of a runtime-notification turn never settles or feeds a queued Relay turn.
      const runtimeNotification = isRuntimeNotificationTurnMessage(msg);
      const queue = runtimeNotification ? undefined : activeTurns.get(tenantId);
      // A notification frame still carries the previous Relay turn's attempt
      // ref, which does not identify it.
      const ref = !runtimeNotification && typeof msg.host_attempt_ref === 'string' ? msg.host_attempt_ref : undefined;
      const absorbedCount = msg.type === 'result' && ref && queue && adapterActive
        ? queue.findIndex(item => item.receipt?.ref === ref) : -1;
      if (queue && absorbedCount > 0) {
        // Runtimes settle turns in order: a result for a later queued turn means
        // the runtime folded the turns ahead of it into that run. They will
        // never see a result of their own.
        for (const absorbed of queue.splice(0, absorbedCount)) if (absorbed.receipt) {
          capture?.gap(absorbed.receipt, 'unpaired_result');
          capture?.finish(absorbed.receipt, 'cancelled');
          rememberAttempt(tenantId, absorbed.receipt);
        }
      }
      const turn = queue?.[0];
      // Active attempts are not subject to the bounded late-settlement cache:
      // a legitimate long-running turn must still be meterable after 5 minutes.
      const activeAttempt = ref ? queue?.find(item => item.receipt?.ref === ref)?.receipt : undefined;
      const cached = ref ? attemptsByRef.get(ref) : undefined;
      const identified = activeAttempt ?? (cached?.tenantId === tenantId ? cached.attempt : undefined);
      if (!adapterActive) {
        // Late facts from a killed/switched runtime cannot drive the new turn.
        if (identified?.runtime === adapter.id) capture?.response(identified, msg);
        else if (msg.host_usage_only === true || msg.type === 'usage_observation') capture?.gap(undefined, 'unpaired_result');
        return;
      }
      if (identified?.runtime && identified.runtime !== adapter.id) { capture?.gap(undefined, 'unpaired_result'); return; }
      if (msg.type === 'usage_observation' || msg.host_usage_only === true ||
          (ref !== undefined && ref !== turn?.receipt?.ref)) {
        // Explicitly identified late frames are persisted but never shift B's
        // queue, reach B's channel, or take B's assignment. Unknown refs are gaps.
        const owner = identified ?? (runtimeNotification
          ? notificationAttempts.get(tenantId) ?? beginNotificationAttempt(tenantId, adapter.id) : undefined);
        if (owner) capture?.response(owner, msg);
        else capture?.gap(undefined, 'unpaired_result');
        return;
      }
      if (msg.type === 'work_process' && (!turn ||
        (typeof msg.correlation_id === 'string' && msg.correlation_id !== turn.context.correlationId))) return;
      const notification = runtimeNotification
        ? notificationAttempts.get(tenantId) ?? beginNotificationAttempt(tenantId, adapter.id) : undefined;
      if (turn?.receipt) capture?.response(turn.receipt, msg);
      else if (notification) {
        capture?.response(notification, msg);
        if (msg.type === 'result') notificationAttempts.delete(tenantId);
      } else if (msg.type === 'result') capture?.gap(undefined, 'unpaired_result');
      if (turn) {
        if (msg.type === 'assistant') turn.sawResponse = true;
        const inferred = inferTurnEffect(msg);
        if (inferred === 'side-effect-observed' || (inferred === 'read-only-effect' && turn.context.effect === 'no-effect')) {
          turn.context.effect = inferred;
        }
      }
      if (turn && turn.context.deliveryVisibility !== 'control') {
        for (const event of publicWorkEvents(adapter.id, msg)) {
          emitter.emit('response', tenantId, { type: 'work_process', process_event: event });
        }
      }
      const delivered = turn?.context.deliveryVisibility === 'control'
        ? { ...msg, delivery_visibility: 'control' }
        : msg;
      const resultSession = adapter.get(tenantId);
      const correlated = msg.type === 'result' && resultSession && turn?.context.idempotencyKey.startsWith('operation_v1_')
        ? {...delivered, host_turn_idempotency_key:turn.context.idempotencyKey,
          host_session_ref:runtimeAuthorityRef(resultSession.sessionId)}
        : delivered;
      emitter.emit('response', tenantId, correlated);
      const spawned = runningSession(tenantId, adapter);
      const recorded = adapter.id === 'cc' && typeof msg.session_id === 'string' && msg.session_id ? msg.session_id : undefined;
      if (recorded && msg.type === 'system' && msg.subtype === 'init' && spawned) {
        nativeSessions.set(tenantId, {spawned, native: recorded});
      }
      rolloverHints.observe(tenantId, msg, {sessionId: recorded ?? nativeOf(tenantId, spawned), wi: hintWi(tenantId)});
      if (msg.type === 'result' && queue) {
        if (msg.is_error === true) terminalResultErrors.add(tenantId);
        const settled = queue.shift();
        if(settled)settled.completed=true;
        if (settled?.receipt) rememberAttempt(tenantId, settled.receipt);
        if (queue.length === 0) activeTurns.delete(tenantId);
      }
    });
    adapter.on('exit', (tenantId, code, meta) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      // A per-turn child exit must only settle its own opaque attempt: Codex A
      // can exit after its result synchronously dispatches queued B.
      const exitRef = typeof meta?.hostAttemptRef === 'string' ? meta.hostAttemptRef : undefined;
      const cachedExit = exitRef ? attemptsByRef.get(exitRef) : undefined;
      const exitedAttempt = exitRef ? activeTurns.get(tenantId)?.find(t => t.receipt?.ref === exitRef)?.receipt
        ?? (cachedExit?.tenantId === tenantId ? cachedExit.attempt : undefined) : undefined;
      if (exitedAttempt) {
        capture?.finish(exitedAttempt, code === 0 ? 'completed' : 'failed');
        rememberAttempt(tenantId, exitedAttempt);
        const queue = activeTurns.get(tenantId);
        const index = queue?.findIndex((turn) => turn.receipt?.ref === meta?.hostAttemptRef) ?? -1;
        if (index >= 0 && queue) {
          queue.splice(index, 1);
          if (queue.length === 0) activeTurns.delete(tenantId);
        }
      } else if (!meta?.hostAttemptRef && !((adapter.id === 'codex' || adapter.id === 'agy') && code === 0)) {
        for (const turn of activeTurns.get(tenantId) ?? []) {
          if (turn.receipt) capture?.finish(turn.receipt, 'failed');
        }
      }
      const control=activeTurns.get(tenantId)?.[0]?.context.deliveryVisibility==='control';
      emitter.emit('exit',tenantId,code,control?{...meta,suppressGenericRecoveryToast:true}:meta);
    });
    adapter.on('error', (tenantId, error) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      if (terminalResultErrors.delete(tenantId) || typeof (error as Error & {hostAttemptRef?: unknown}).hostAttemptRef === 'string') {
        emitter.emit('error', tenantId, error); return;
      }
      void fallbackActiveTurn(adapter, tenantId, error).then((handled) => {
        if (!handled) emitter.emit('error', tenantId, error);
      });
    });
    adapter.on('turn-warning', (tenantId, currentTurn, maxTurns) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      if(activeTurns.get(tenantId)?.[0]?.context.deliveryVisibility==='control')return;
      emitter.emit('turn-warning', tenantId, currentTurn, maxTurns);
    });
    adapter.on('session-end', (tenantId, reason) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      if (reason.type === 'idle-reclaimed') {
        // The adapter removes this run: its entry goes with it (a later launch keeps its own).
        releaseRunEntry(tenantId, runEntries.get(tenantId));
        // Adapters reclaim only a runtime with no turn in flight, so anything
        // still queued here is bookkeeping that never settled, not an
        // interrupted turn.
        for (const stale of activeTurns.get(tenantId) ?? []) if (stale.receipt) {
          capture?.finish(stale.receipt, 'cancelled');
          rememberAttempt(tenantId, stale.receipt);
        }
        activeTurns.delete(tenantId);
      }
      const turn = activeTurns.get(tenantId)?.[0];
      if (turn && reason.type === 'runtime-recovery-required') {
        turn.recoveryRequiredEmitted = true;
      }
      if (turn?.context.effect === 'side-effect-observed' && reason.type !== 'runtime-recovery-required') {
        if (!turn.recoveryRequiredEmitted) {
          turn.recoveryRequiredEmitted = true;
          emitter.emit('session-end', tenantId, {
            type: 'runtime-recovery-required',
            correlationId: turn.context.correlationId,
            runtime: adapter.id,
            effect: turn.context.effect,
            reason: `runtime ended: ${reason.type}`,
          } satisfies SessionEndReason);
        }
        return;
      }
      if (reason.type === 'rate-limited') {
        const error = new Error(`runtime rate limited after ${reason.retryCount} retries`);
        void fallbackActiveTurn(adapter, tenantId, error).then((handled) => {
          if (!handled) emitter.emit('session-end', tenantId, reason);
        });
        return;
      }
      emitter.emit('session-end', tenantId, reason);
    });
    adapter.on('crash-retry', (tenantId) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      capture?.gap(activeTurns.get(tenantId)?.[0]?.receipt, 'native_retry');
      emitter.emit('crash-retry', tenantId);
    });
    adapter.on('turn-replay', (tenantId) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      const turn = activeTurns.get(tenantId)?.[0];
      if (!turn?.receipt) return;
      capture?.finish(turn.receipt, 'failed');
      rememberAttempt(tenantId, turn.receipt);
      turn.receipt = capture?.begin(adapter.id, turn.receiptConfig, turn.context.correlationId, turn.receipt.ref);
      turn.context.hostAttemptRef = turn.receipt?.ref;
      if (turn.receipt) { rememberAttempt(tenantId, turn.receipt); capture?.linkHuman(turn.receipt, humanMessageProof(turn.message)); }
    });
    adapter.on('tool-files', (tenantId, filePaths, workspace) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      emitter.emit('tool-files', tenantId, filePaths, workspace);
    });
    adapter.on('busy-progress', (tenantId, progress) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      emitter.emit('busy-progress', tenantId, progress);
    });
    adapter.on('provider-fallback', (tenantId: string, event: import('./types.js').ProviderFallbackEvent) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      capture?.gap(activeTurns.get(tenantId)?.[0]?.receipt, 'provider_fallback');
      emitter.emit('provider-fallback', tenantId, event);
    });
    adapter.on('session-chain-recovery', (tenantId: string, event: import('./types.js').SessionChainRecoveryEvent) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      emitter.emit('session-chain-recovery', tenantId, event);
    });
    adapter.on('rate-limit-notice', (tenantId: string, info: { retryCount: number; nextDelayMs: number }) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      emitter.emit('rate-limit-notice', tenantId, info);
    });
    adapter.on('turn-effect', (tenantId, effect) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      const turn = activeTurns.get(tenantId)?.[0];
      if (!turn) return;
      if (effect === 'side-effect-observed' || (effect === 'read-only-effect' && turn.context.effect === 'no-effect')) {
        turn.context.effect = effect;
      }
      if (turn.context.deliveryVisibility !== 'control') emitter.emit('turn-effect', tenantId, effect);
    });
    adapter.on('stream-delta', (tenantId, delta, correlationId) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      if (activeTurns.get(tenantId)?.[0]?.context.deliveryVisibility === 'control') return;
      emitter.emit('stream-delta', tenantId, delta, correlationId);
    });
    adapter.on('native-trace', (tenantId, trace) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      emitter.emit('native-trace', tenantId, trace);
    });
    // CC print mode only: the occupancy a turn attempt's own successful result committed.
    adapter.on('context-usage', (tenantId, usage) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      rolloverHints.occupy(tenantId, usage.tokens, usage.sessionId ?? nativeOf(tenantId, runningSession(tenantId, adapter)));
    });
    // CC print mode only: an Agent's confirmed request_compact runs as a control turn, queued like
    // any turn; its fences (cc-compact.ts) refuse it in any other session or process.
    adapter.on('compact-request', (tenantId, request) => {
      if (!isActiveAdapterEvent(adapter, tenantId)) return;
      sendTurn(tenantId, compactTurn(request)).catch((error: unknown) => {
        console.warn({ ts: new Date().toISOString(), level: 'warn', tenant: tenantId, msg: 'request_compact turn dropped',
          error: error instanceof Error ? error.message : String(error) });
      });
    });
    // CC print mode only: once the requested compaction is done, a public Host turn tells the Agent to
    // go on, its reply delivered to the channel like any turn's; fenced like the compact turn. A turn
    // already accepted for this conversation goes on by itself, so none is added then.
    adapter.on('compact-done', (tenantId, done) => {
      if (!isActiveAdapterEvent(adapter, tenantId) || activeTurns.get(tenantId)?.length) return;
      const turn = compactContinueTurn(done);
      sendTurn(tenantId, turn).catch((error: unknown) => {
        warnCompactContinueDropped(tenantId, turn, error instanceof Error ? error.message : String(error));
      });
    });
  }

  async function sendTurn(
    tenantId: string,
    message: StreamJsonMessage,
    durableIdempotencyKey?: string,
    submit?: TurnSubmitOptions,
  ): Promise<void> {
    const assertRecovery = (recovery = submit?.recovery): void => {
      if (recovery && !recovery.isCurrent()) throw new Error('recovery_cancelled');
    };
    assertRecovery();
    if(custodyFrozen&&!submit?.onAccepted&&!durableIdempotencyKey)throw new Error('turn_custody_not_accepted');
    const paused=adoptionEpochs.get(tenantId)?.custody;
    if(paused&&!(paused.confirmed&&submit?.recovery?.canSubmit())){
      if(paused.confirmed&&!custodyFrozen&&options.stateManager&&!options.stateManager.getSession(tenantId)?.pendingMaintenanceTurns?.length&&!adoptionControls.get(tenantId)?.canSubmit())await manager.waitForRecovery(tenantId);
      else await paused.promise;
    }
    const fallback=activeFallbacks.get(tenantId);if(fallback?.pending.size)await fallback.released;
    assertRecovery();
    if (submit?.recovery && submit.recovery.poolKey !== tenantId) throw new Error('recovery_ticket_mismatch');
    if (submit?.recovery && !submit.recovery.canSubmit()) throw new Error('recovery_cancelled');
    const hintable = carriesRolloverHint(message);
    const arrival: TurnArrival = { seq: submit?.seq ?? nextTurnSeq(), accepted: () => {
      if (!arrival.recovery || arrival.recovery.isCurrent()) submit?.onAccepted?.();
      if(!custodyFrozen&&options.stateManager&&adoptionEpochs.get(tenantId)?.custody?.confirmed&&!options.stateManager.getSession(tenantId)?.pendingMaintenanceTurns?.length)finishCustody(tenantId);
    },
      owned: Boolean(submit?.onAccepted) || Boolean(durableIdempotencyKey), resume: submit?.resume, recovery: submit?.recovery };
    // Queue, never drop: a held barrier delays the turn until it is released.
    // A resumed record of a turn waiting at the barrier goes out from there.
    if (await options.barrier?.admit(tenantId, tenantRuntime.get(tenantId) ?? 'unknown', message, arrival) === 'held_here') return;
    assertRecovery(arrival.recovery);
    if (arrival.recovery && !arrival.recovery.canSubmit()) throw new Error('recovery_cancelled');
    const adapter = adapterForTenant(tenantId);
    // An internal delivery that waited here (the barrier) for a conversation that has since
    // switched goes no further. The adapter's own check where it starts the turn is the one that
    // counts; an adapter without one has this check only.
    if (internalTurnRefused(message, adapter.get(tenantId))) {
      settleInternalTurn(message, 'refused');
      if (isCompactTurn(message)) warnCompactDropped(tenantId, compactTurnSession(message), 'session_or_process_changed');
      else if (isCompactContinueTurn(message)) warnCompactContinueDropped(tenantId, message, 'session_or_process_changed');
      arrival.accepted();
      return;
    }
    if (!adapter.fencesInternalTurns) {
      settleInternalTurn(message, 'consumed');
      message = withoutInternalTurnFence(message);
    }
    // An adapter that queues turns asks for the hint as it writes the turn to
    // a process, so a turn queued behind a compacting one counts that
    // compaction and a turn the pool hands to a replacement process is decided
    // for that process's session; for the others it is decided here.
    const prepareInput = hintable && adapter.preparesInput ? hintPreparer(tenantId) : undefined;
    if (hintable && !adapter.preparesInput) message = hintedInput(tenantId, message, nativeOf(tenantId, runningSession(tenantId)));
    const queue = activeTurns.get(tenantId) ?? [];
    if (queue.length > 0 && adapter.id === 'pi') {
      if (
        durableIdempotencyKey
        && queue.some((turn) => turn.context.idempotencyKey === durableIdempotencyKey)
      ) {
        arrival.accepted();
        return;
      }
      if (durableIdempotencyKey) throw new Error('A distinct durable entry cannot be steered into another active turn');
      if (!adapter.steer) throw new Error(`Conversation runtime ${adapter.id} cannot accept input while busy`);
      capture?.gap(queue[0]?.receipt, 'steering');
      if (queue[0]?.receipt) capture?.linkHuman(queue[0].receipt, humanMessageProof(message));
      await adapter.steer(tenantId, message);
      arrival.accepted();
      return;
    }
    if (durableIdempotencyKey && !/^operation_v1_[A-Za-z0-9_.:-]+$/.test(durableIdempotencyKey)) {
      throw new Error('durable conversation idempotency key is invalid');
    }
    // The same durable entry is already active: that turn holds it.
    if (durableIdempotencyKey && queue.some(item => item.context.idempotencyKey === durableIdempotencyKey)) {
      arrival.accepted();
      return;
    }
    const correlationId = durableIdempotencyKey
      ? `turn:entry:${durableIdempotencyKey}`
      : `turn:${randomUUID()}`;
    let config = tenantConfig.get(tenantId);
    // A binding the runtime withdrew (agy changed its native conversation) is not carried by
    // this turn's Host receipt, nor by a respawn of this tenant.
    if (config?.computeCostBinding && adapter.runtimeUsageBinding
      && adapter.runtimeUsageBinding(tenantId)?.binding_sha256 !== config.computeCostBinding.binding_sha256) {
      config = { ...config, computeCostBinding: undefined };
      tenantConfig.set(tenantId, config);
    }
    if (durableIdempotencyKey) {
      const disposition = capture?.dispatchDisposition?.(adapter.id, config, correlationId);
      // Metering is shadow evidence only.  Preserve recovery uncertainty, but
      // never change the pre-existing sendIdempotent admission/replay policy.
      if (disposition === 'accepted' || disposition === 'recovery_unknown') {
        capture?.markRecoveryUnknown?.(adapter.id, config, correlationId);
      }
    }
    const turn: ActiveTurn = {
      message,
      sawResponse: false,
      fallbackInProgress: false,
      recoveryRequiredEmitted: false,
      attemptedFallbacks: new Set(),
      context: {
        arrival,
        correlationId,
        idempotencyKey: durableIdempotencyKey ?? correlationId,
        effect: 'no-effect',
        deliveryVisibility: message.delivery_visibility === 'control' ? 'control' : 'public',
        ...(prepareInput ? {prepareInput, declaredWi: (session: string | undefined) =>
          rolloverHints.declared(tenantId, nativeOf(tenantId, session))} : {}),
      },
    };
    const nativeSession = adapter.get(tenantId)?.sessionId;
    // A durable operation is bound to its persisted session tuple. Do not
    // replace that identity with a process-local adapter session on restart.
    turn.receiptConfig = config ? {...config, sessionId:durableIdempotencyKey ? config.sessionId : (nativeSession || config.sessionId),
      computeCostBinding:config.computeCostBinding ? {...config.computeCostBinding} : undefined} : undefined;
    turn.receipt = capture?.begin(adapter.id, turn.receiptConfig, correlationId);
    turn.context.hostAttemptRef = turn.receipt?.ref;
    if (turn.receipt) {
      rememberAttempt(tenantId, turn.receipt); capture?.linkHuman(turn.receipt, humanMessageProof(message));
      dispatchedTurns.set(tenantId, {runtime: adapter.id, config: turn.receiptConfig, ref: turn.receipt.ref});
    }
    queue.push(turn);
    activeTurns.set(tenantId, queue);
    try {
      assertRecovery(arrival.recovery);
      await adapter.send(tenantId, message, turn.context);
      assertRecovery(arrival.recovery);
      if (!adapter.admitsTurns) arrival.accepted();
    } catch (error) {
      // A durable hand-back or manager-owned fallback is an ownership outcome,
      // not a failed user turn. Do not emit a second admission receipt here.
      if(error instanceof TurnCustodyTransferred)return;
      arrival.failed?.(error);
      if (turn.receipt) capture?.finish(turn.receipt, 'failed');
      const index = queue.indexOf(turn);
      if (index >= 0) queue.splice(index, 1);
      if (queue.length === 0 && activeTurns.get(tenantId) === queue) activeTurns.delete(tenantId);
      throw error;
    }
  }

  const manager: ConversationRuntimeManager = {
    id: 'cc',
    async waitForRecovery(poolKey,ticket){
      for(;;){
        await options.barrier?.waitForRecovery?.(poolKey,ticket);
        const paused=adoptionEpochs.get(poolKey)?.custody;
        if(paused&&paused.confirmed&&!ticket&&!custodyFrozen&&!adoptionControls.get(poolKey)?.canSubmit()&&options.stateManager&&!options.stateManager.getSession(poolKey)?.pendingMaintenanceTurns?.length){finishCustody(poolKey,paused);continue;}
        if(paused&&!(paused.confirmed&&ticket?.canSubmit())){await paused.promise;continue;}
        const fallback=activeFallbacks.get(poolKey);if(fallback?.pending.size){await fallback.released;continue;}
        return;
      }
    },
    prepareMaintenance(){custodyFrozen=true;prepareOwners(undefined,'resume');},
    maintenanceUnsecured(){
      const keys=new Set([...adapters.values()].flatMap(adapter=>adapter.custodyKeys?.()??[]));
      for(const [key,operation] of activeFallbacks)if(operation.pending.size)keys.add(key);
      for(const [key,epoch] of adoptionEpochs)if(epoch.custody&&!epoch.custody.confirmed)keys.add(key);
      return keys.size;
    },
    releaseMaintenance(){
      custodyFrozen=false;for(const adapter of adapters.values())adapter.releaseCustody?.();
      for(const [key,epoch] of adoptionEpochs){const paused=epoch.custody;if(!paused?.confirmed)continue;
        // A released hold did not stop this process: undo only our anticipatory interruption flags.
        const session=options.stateManager?.getSession(key);
        const live=manager.get(key),headFinished=!paused.hadInFlight||paused.head?.completed;
        const originalSession=paused.binding?paused.binding.isCurrent()&&session?.sessionId===paused.binding.sessionId()
          &&((live&&live.state!=='dead')||headFinished):session?.sessionId===paused.sessionId;
        if(paused.baseline&&originalSession)options.stateManager!.updateSession(key,paused.baseline);
        if(options.stateManager)options.stateManager.flushStrict();
        if(options.barrier?.retryRecovery)void options.barrier.retryRecovery(key,missingCustodyPlan(key)).then(()=>finishCustody(key,paused),error=>{
          console.warn({module:'conversation-runtime',msg:'maintenance custody recovery blocked',tenantId:key,error:String(error)});
        });
        else if(!options.stateManager?.getSession(key)?.pendingMaintenanceTurns?.length)finishCustody(key,paused);
      }
    },
    prepareShutdown(){custodyFrozen=true;prepareOwners(undefined,'resume');shutdownPrepared=true;},
    beginRecoveryControl(poolKey,intent:CustodyIntent='cancel') {
      const makeUnscoped = (): RecoveryControl => {
        const controller = new AbortController(); let active = true;
        return { poolKey, signal: controller.signal, isCurrent: () => !controller.signal.aborted, canSubmit: () => active && !controller.signal.aborted,
          async finish(outcome) {
            if (!active) throw new Error('recovery_control_superseded'); active = false;
            if (outcome === 'failed') controller.abort();
          } };
      };
      const base=options.barrier?.beginRecoveryControl
        ?options.barrier.beginRecoveryControl(poolKey,()=>prepareOwners(poolKey,intent))
        :(prepareOwners(poolKey,intent),makeUnscoped());
      invalidateAdoptions(poolKey);
      const control: RecoveryControl = { ...base, async finish(outcome) {
        await base.finish(outcome);
        if(outcome==='ready')finishCustody(poolKey);
        if (adoptionControls.get(poolKey) === control) adoptionControls.delete(poolKey);
      } };
      adoptionControls.set(poolKey, control);
      return control;
    },
    async runRecovery(poolKey) {
      const fallback=activeFallbacks.get(poolKey);
      if(adoptionEpochs.get(poolKey)?.custody?.confirmed===false||fallback?.pending.size&&!fallback.isCurrent())prepareOwners(poolKey,'resume');
      if (!options.barrier?.runRecovery) throw new Error('recovery_operation_unavailable');
      await options.barrier.runRecovery(poolKey);finishCustody(poolKey);
    },
    registerRecovery(poolKey, operation, owner) {
      if (!options.barrier?.registerRecovery) throw new Error('recovery_registration_unavailable');
      options.barrier.registerRecovery(poolKey, operation, owner);
      // Reload invalidates ordinary not-yet-adopted spawns, while an explicit
      // in-progress control keeps its own adoption identity across registration.
      if (!adoptionControls.get(poolKey)?.canSubmit()) invalidateAdoptions(poolKey);
    },
    async retryRecovery(poolKey) {
      const fallback=activeFallbacks.get(poolKey);
      if(adoptionEpochs.get(poolKey)?.custody?.confirmed===false||fallback?.pending.size&&!fallback.isCurrent())prepareOwners(poolKey,'resume');
      if (!options.barrier?.retryRecovery) throw new Error('recovery_operation_unavailable');
      await options.barrier.retryRecovery(poolKey,missingCustodyPlan(poolKey));finishCustody(poolKey);
    },
    register(adapter: ConversationRuntimeAdapter): void {
      if (adapters.has(adapter.id)) {
        throw new Error(`Conversation runtime adapter already registered: ${adapter.id}`);
      }
      adapters.set(adapter.id, adapter);
      relayEvents(adapter);
    },
    resolveRuntime: resolveConversationRuntimeId,
    resolveRuntimePreference: resolveConversationRuntimePreference,
    onRuntimeFallback(handler: (event: ConversationRuntimeFallbackEvent) => void): void {
      emitter.on('runtime-fallback', handler);
    },
    onContextSoftWarning(handler: (event: ContextSoftWarningEvent) => void): void {
      emitter.on('context-soft-warning', handler);
    },
    async spawn(config: ConversationSpawnConfig): Promise<ConversationProcess> {
      // Each attempt gets a distinct publication identity, even if a caller reuses its config object.
      const epoch = adoptionEpoch(config.tenantId), inherited = config.adoptionFence;
      const signal = inherited ? AbortSignal.any([epoch.signal, inherited.signal]) : epoch.signal;
      config = { ...config, adoptionFence: { signal,
        isCurrent: () => !signal.aborted && adoptionEpochs.get(config.tenantId) === epoch && (!inherited || inherited.isCurrent()) } };
      const assertRecovery = (): void => {
        if (config.adoptionFence && !config.adoptionFence.isCurrent()) throw new Error('recovery_cancelled');
        if (config.recoveryTicket && !config.recoveryTicket.isCurrent()) throw new Error('recovery_cancelled');
      };
      assertRecovery();
      if (config.recoveryTicket && config.recoveryTicket.poolKey !== config.tenantId) throw new Error('recovery_ticket_mismatch');
      if (config.recoveryTicket && !config.recoveryTicket.canSubmit()) throw new Error('recovery_cancelled');
      let detach = (): void => {};
      const aborted = new Promise<never>((_resolve, reject) => {
        const abort = (): void => reject(new Error('recovery_cancelled'));
        signal.addEventListener('abort', abort, { once: true }); detach = () => signal.removeEventListener('abort', abort);
        if (signal.aborted) abort();
      });
      try { await Promise.race([options.barrier?.waitForRecovery?.(config.tenantId, config.recoveryTicket), aborted]); }
      finally { detach(); }
      assertRecovery();
      // Agent metadata comes from the Host's registered route, including ordinary
      // non-WI dispatches. A telemetry lookup must not alter business admission.
      try {
        const agentId = options.resolveMeteringAgent?.(config.tenantId);
        if (agentId) config = {...config, meteringAgentId: agentId};
      } catch { /* unresolved metadata remains unknown */ }
      assertRecovery();
      const preference = resolveConversationRuntimePreference(config);
      if (
        config.conversationRuntime
        && config.runtimeSessionBinding
        && (
          config.runtimeSessionBinding.runtime !== preference[0]
          || config.runtimeSessionBinding.sessionId !== config.sessionId
        )
      ) {
        throw new Error(
          `Runtime session binding mismatch: persisted=${config.runtimeSessionBinding.runtime}:${config.runtimeSessionBinding.sessionId} selected=${preference[0]}:${config.sessionId}`,
        );
      }
      const failures: Array<{ runtime: ConversationRuntimeId; error: unknown }> = [];
      let publishedConfig: ConversationSpawnConfig | undefined;
      adapters.get('codex')?.setYoloDefaultMode?.(config.tenantId, config.codexYoloDefault === true);
      // Before any runtime proves its native session (an agy conversation is retained while it
      // starts): the proof names this launch's channel as the entry. Every exit below that does not
      // return a started run gives the record back, and only while this launch still holds it.
      const entryHold = beginConversationEntry(config.tenantId, config.conversationEntry);
      try {
        for (let index = 0; index < preference.length; index++) {
          assertRecovery();
          const runtime = preference[index];
          const entryReceipt = capture?.begin(runtime, config, 'spawn', undefined, false);
          let spawned: ConversationProcess | undefined;
          const adapter = adapterFor(runtime);
          try {
            // If previous runtimes failed, inject fallback context for the new session.
            const spawnConfig = failures.length > 0
              ? {
                  ...config,
                  ...usageBindingForRuntime(config, runtime),
                  runtime,
                  fallbackContext: {
                    previousSessionJsonlPath: 'session-not-yet-created',
                    previousRuntime: failures[failures.length - 1].runtime,
                    reason: sanitizeRuntimeError(failures[failures.length - 1].error),
                  } satisfies import('./types.js').FallbackContext,
                }
              : { ...config, runtime };
            assertRecovery();
            if (config.recoveryTicket && !config.recoveryTicket.canSubmit()) throw new Error('recovery_cancelled');
            const process = spawned = await adapter.spawn(spawnConfig);
            assertRecovery();
            if (config.recoveryTicket && !config.recoveryTicket.canSubmit()) throw new Error('recovery_cancelled');
            if (entryReceipt) capture?.finish(entryReceipt, 'completed');
            tenantRuntime.set(config.tenantId, runtime);
            // Recovery submission is a one-attempt capability. A future ordinary
            // fallback/restart keeps its adoption epoch, not this spent permit.
            const { recoveryTicket: _recoveryTicket, ...retainedConfig } = config;
            publishedConfig = retainedConfig;
            tenantConfig.set(config.tenantId, publishedConfig);
            if (failures.length > 0) {
              const previous = failures[failures.length - 1];
              emitter.emit('runtime-fallback', {
                tenantId: config.tenantId,
                from: previous.runtime,
                to: runtime,
                reason: sanitizeRuntimeError(previous.error),
                attemptIndex: index,
              } satisfies ConversationRuntimeFallbackEvent);
            }
            assertRecovery();
            if (startConversationEntry(config.tenantId, entryHold)) runEntries.set(config.tenantId, entryHold);
            return { ...process, runtime };
          } catch (error) {
            if (entryReceipt) capture?.finish(entryReceipt, 'failed');
            if ((config.adoptionFence && !config.adoptionFence.isCurrent()) || (config.recoveryTicket && (!config.recoveryTicket.isCurrent() || !config.recoveryTicket.canSubmit()))) {
              // Never remove a replacement that appeared while the old spawn was pending.
              const current = adapter.get(config.tenantId);
              if (spawned && (current === spawned || (spawned.process && current?.process === spawned.process))) {
                try { await adapter.kill(config.tenantId); } catch { /* The cancelled attempt is not eligible for fallback. */ }
              }
              if (publishedConfig && tenantConfig.get(config.tenantId) === publishedConfig) {
                tenantConfig.delete(config.tenantId);
                tenantRuntime.delete(config.tenantId);
              }
              throw new Error('recovery_cancelled');
            }
            failures.push({ runtime, error });
          }
        }

        if (failures.length === 1) {
          throw failures[0].error;
        }
        const summary = failures.map((failure) => `${failure.runtime}: ${sanitizeRuntimeError(failure.error)}`).join('; ');
        throw new Error(`All conversation runtimes failed: ${summary}`);
      } catch (error) {
        // No run started (failed, cancelled or superseded): the run before it, if any, stands again.
        failConversationEntry(config.tenantId, entryHold);
        throw error;
      }
    },
    async send(tenantId: string, message: StreamJsonMessage, submit?: TurnSubmitOptions): Promise<void> {
      await sendTurn(tenantId, message, undefined, submit);
    },
    async sendIdempotent(
      tenantId: string,
      message: StreamJsonMessage,
      idempotencyKey: string,
      submit?: TurnSubmitOptions,
    ): Promise<void> {
      await sendTurn(tenantId, message, idempotencyKey, submit);
    },
    async injectInput(tenantId: string, text: string): Promise<void> {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.injectInput) {
        throw new Error(`Conversation runtime ${adapter.id} does not support injectInput`);
      }
      await adapter.injectInput(tenantId, text);
    },
    async abortTurn(tenantId: string): Promise<void> {
      const adapter = adapterForTenant(tenantId);
      if (adapter.abortTurn) {
        await adapter.abortTurn(tenantId);
        const turn = activeTurns.get(tenantId)?.[0];
        if (turn?.receipt) capture?.finish(turn.receipt, 'cancelled');
        return;
      }
      const process = adapter.get(tenantId)?.process;
      if (!process) throw new Error(`Conversation runtime ${adapter.id} does not support turn abort`);
      process.kill('SIGINT');
      const turn = activeTurns.get(tenantId)?.[0];
      if (turn?.receipt) capture?.finish(turn.receipt, 'cancelled');
    },
    async setModel(tenantId: string, model: ConversationModelRoute): Promise<void> {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.setModel) {
        throw new Error(`Conversation runtime ${adapter.id} does not support native model switching`);
      }
      await adapter.setModel(tenantId, model);
    },
    async listModels(tenantId: string): Promise<ConversationRuntimeModelOption[]> {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.listModels) return [];
      return adapter.listModels(tenantId);
    },
    async setThinkingLevel(tenantId, level): Promise<void> {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.setThinkingLevel) throw new Error(`Conversation runtime ${adapter.id} does not support native thinking levels`);
      await adapter.setThinkingLevel(tenantId, level);
      // A respawn of this tenant (fallback, crash restart) keeps the level.
      const config = tenantConfig.get(tenantId);
      if (config) tenantConfig.set(tenantId, { ...config, reasoningLevel: level });
    },
    async listThinkingLevels(tenantId) {
      const adapter = adapterForTenant(tenantId);
      return adapter.listThinkingLevels ? adapter.listThinkingLevels(tenantId) : [];
    },
    bindRuntimeUsage(tenantId, binding): void {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.bindRuntimeUsage) throw new Error(`Conversation runtime ${adapter.id} does not take a WI usage binding`);
      adapter.bindRuntimeUsage(tenantId, binding);
      // Host receipts of the next turns, and a respawn of this tenant, carry it.
      const config = tenantConfig.get(tenantId);
      if (config) tenantConfig.set(tenantId, { ...config, computeCostBinding: binding });
    },
    async compact(tenantId, customInstructions) {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.compact) throw new Error(`Conversation runtime ${adapter.id} does not support native compaction`);
      capture?.gap(activeTurns.get(tenantId)?.[0]?.receipt, 'automatic_compaction');
      return adapter.compact(tenantId, customInstructions);
    },
    async getNativeState(tenantId) {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.getNativeState) throw new Error(`Conversation runtime ${adapter.id} does not expose native state`);
      return adapter.getNativeState(tenantId);
    },
    async getNativeSessionStats(tenantId) {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.getNativeSessionStats) throw new Error(`Conversation runtime ${adapter.id} does not expose native session stats`);
      return adapter.getNativeSessionStats(tenantId);
    },
    async activateRuntimeUsageBaseline(tenantId) {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.activateRuntimeUsageBaseline) throw new Error(`Conversation runtime ${adapter.id} does not expose usage baseline activation`);
      return adapter.activateRuntimeUsageBaseline(tenantId);
    },
    async sealRuntimeUsage(tenantId) {
      const adapter = adapterForTenant(tenantId);
      if (!adapter.sealRuntimeUsage) throw new Error(`Conversation runtime ${adapter.id} does not expose usage sealing`);
      return adapter.sealRuntimeUsage(tenantId);
    },
    async kill(tenantId: string): Promise<void> {
      if(custodyFrozen&&!shutdownPrepared)throw new Error('maintenance_in_progress');
      returnFallbackCustody(tenantId);
      const selected=tenantRuntime.get(tenantId);
      const adapter=selected?adapters.get(selected):[...adapters.values()].find(candidate=>candidate.get(tenantId));
      if(!adapter)return;
      const config = tenantConfig.get(tenantId), runtime = tenantRuntime.get(tenantId);
      const queue = activeTurns.get(tenantId), process = adapter.get(tenantId), entryHold = runEntries.get(tenantId);
      await adapter.kill(tenantId);
      const current = adapter.get(tenantId);
      const replaced = current && current !== process && !(process?.process && current.process === process.process);
      if (replaced) return;
      if (activeTurns.get(tenantId) === queue) {
        for (const turn of queue ?? []) if (turn.receipt) {
          capture?.finish(turn.receipt, 'cancelled'); rememberAttempt(tenantId, turn.receipt);
        }
        activeTurns.delete(tenantId);
      }
      if (tenantConfig.get(tenantId) === config && tenantRuntime.get(tenantId) === runtime) {
        tenantRuntime.delete(tenantId); tenantConfig.delete(tenantId);
        rolloverHints.forget(tenantId); nativeSessions.delete(tenantId);
        releaseRunEntry(tenantId, entryHold);
      }
    },
    async killAll(): Promise<void> {
      for(const tenantId of activeFallbacks.keys())returnFallbackCustody(tenantId);
      invalidateAdoptions();
      await Promise.all(Array.from(adapters.values(), (adapter) => adapter.killAll()));
      for (const [tenantId, turns] of activeTurns) for (const turn of turns) if (turn.receipt) {
        capture?.finish(turn.receipt, 'cancelled');
        rememberAttempt(tenantId, turn.receipt);
      }
      tenantRuntime.clear();
      tenantConfig.clear();
      activeTurns.clear();
      terminalResultErrors.clear();
      nativeSessions.clear();
      runEntries.clear();
      forgetConversationEntries();
    },
    get(tenantId: string): ConversationProcess | undefined {
      const runtime = tenantRuntime.get(tenantId);
      if (runtime) return adapters.get(runtime)?.get(tenantId);

      for (const adapter of adapters.values()) {
        const process = adapter.get(tenantId);
        if (process) return process;
      }
      return undefined;
    },
    getAll(): ConversationProcess[] {
      return Array.from(adapters.values()).flatMap((adapter) => adapter.getAll());
    },
    getStatus():ConversationStatusInfo[]{
      const status=Array.from(adapters.values()).flatMap(adapter=>adapter.getStatus());
      const ownedKeys=new Set([...adapters.values()].flatMap(adapter=>adapter.custodyKeys?.()??[]));
      for(const [key,operation] of activeFallbacks)if(operation.pending.size)ownedKeys.add(key);
      for(const [key,epoch] of adoptionEpochs)if(epoch.custody&&!epoch.custody.confirmed)ownedKeys.add(key);
      for(const tenantId of ownedKeys)if(!status.some(row=>row.tenantId===tenantId&&row.state==='busy'))
        status.push({tenantId,runtime:tenantRuntime.get(tenantId)??'cc',state:'busy',pid:undefined,lastActivity:Date.now(),spawnedAt:Date.now(),restartCount:0});
      return status;
    },
    setYoloMode(tenantId: string, enabled: boolean): void {
      const adapter = adapters.get('codex');
      if (!adapter?.setYoloMode) {
        if (!enabled) return;
        throw new Error('Codex conversation runtime adapter does not support YOLO mode');
      }
      adapter.setYoloMode(tenantId, enabled);
    },
    clearYoloMode(tenantId: string): void {
      adapters.get('codex')?.clearYoloMode?.(tenantId);
    },
    setYoloDefaultMode(tenantId: string, enabled: boolean): void {
      adapters.get('codex')?.setYoloDefaultMode?.(tenantId, enabled);
    },
    getYoloOverrideMode(tenantId: string): boolean | undefined {
      return adapters.get('codex')?.getYoloOverrideMode?.(tenantId);
    },
    getYoloMode(tenantId: string): boolean {
      return adapters.get('codex')?.getYoloMode?.(tenantId) ?? false;
    },
    on(event: string, handler: (...args: unknown[]) => void): void {
      // eslint-disable-next-line @typescript-eslint/no-explicit-any
      emitter.on(event, handler as (...args: any[]) => void);
    },
    emitShutdown(): Set<string> {
      if(!shutdownPrepared)manager.prepareShutdown();
      invalidateAdoptions();
      const notified = new Set<string>();
      for (const adapter of adapters.values()) {
        for (const id of adapter.emitShutdown()) notified.add(id);
      }
      return notified;
    },
    async drainBusySessions(timeoutMs: number): Promise<Set<string>> {
      const remaining = new Set<string>();
      const drains: Promise<void>[] = [];
      for (const adapter of adapters.values()) {
        if (!adapter.drainBusySessions) continue;
        drains.push(
          adapter.drainBusySessions(timeoutMs).then((stillBusy) => {
            for (const id of stillBusy) remaining.add(id);
          }).catch(() => { /* best-effort */ }),
        );
      }
      await Promise.all(drains);
      return remaining;
    },
    dispose(): void {
      invalidateAdoptions();
      adoptionControls.clear();
      for (const adapter of adapters.values()) adapter.dispose();
      adapters.clear();
      tenantRuntime.clear();
      tenantConfig.clear();
      activeTurns.clear();
      clearAttempts();
      terminalResultErrors.clear();
      emitter.removeAllListeners();
    },
  } as ConversationRuntimeManager;

  return manager;
}
