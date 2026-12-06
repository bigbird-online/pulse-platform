import { stripRelaySecrets } from './relay-secrets.js';
import { spawn as cpSpawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtempSync, readFileSync, realpathSync, rmSync, statSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';
import { buildPulseCodexModelArgs, resolvePulseCodexBin, resolvePulseCodexModel, resolvePulseRuntimePriority } from './codex-defaults.js';
import { resolveClaudeRuntimeModel } from './model-context.js';
import type { RuntimeId } from './types.js';
import { isRateLimitFailureMessage, observeCcRateLimitEvent } from './cc-quota-observation.js';
import { spawnOwnedProcess } from './owned-process.js';
import { forgetNativeSession, observeScheduledSession, scheduledCodexCoreArguments, type ScheduledNativeSession } from './native-core-runtime.js';
import { captureScheduledSession } from './collaboration-capture.js';
import { stripInheritedProviderRoutingEnv } from './provider-routing-env.js';
import { CC_OAUTH_ENV_FILE, readCcSubscriptionToken, assertNoCcTokenCopies, applyCcSubscriptionAuth, ccSubscriptionSettings } from './cc-subscription-auth.js';
import { addCcWriteBoundarySettings, ccPiStateRoot, ccWriteRoots, type CcRepoAccess, type PiAgentLease } from './cc-write-boundary.js';
import { ccHostMcp, type CcSessionWiMcp } from './cc-session-wi-mcp.js';
import { CC_CHILD_ENV, CC_CHILD_SETTINGS, CC_DISALLOWED_TOOL_ARGS, CC_GIT_RULES, ccAgentWorktreeGuardSettings, type CcPromptOptions } from './cc-session-settings.js';
import { addCcHostHookSettings, mergeCcSettingsArg } from './session-wi-guard.js';
import { nativeErrorText, redactRuntimeDiagnostic } from './public-runtime-failure.js';
import { QUOTA_RETRY_MARGIN_MS, subscriptionResetAt } from './quota-retry.js';
import { subscriptionLimitMatch } from './subscription-limit.js';

const DEFAULT_RUNTIME_COOLDOWN_MS = 5 * 60 * 1000;
const SIGKILL_DELAY_MS = 5_000;

export interface BatchRunInput {
  /** Recheck execution permission before each provider/fallback attempt. */
  beforeAttempt?: () => void;
  workspace: string;
  prompt: string;
  timeoutMs: number;
  /** Additional non-secret run context exposed to the batch child process. */
  env?: NodeJS.ProcessEnv;
  /** The scheduler run recorded in the native session proof of each attempt. */
  nativeSession?: ScheduledNativeSession;
  maxTurns?: number;
  /** The owner Agent's `ccWriteBoundary`: a CC run may write only inside its workspace. */
  ccWriteBoundary?: boolean;
  /** The owner Agent's `commitRepos` and `allowedDomains`, applied inside its `ccWriteBoundary`. */
  ccRepoAccess?: CcRepoAccess;
  /** The owner Agent's `ccPrompt`: a CC run applies `gitStatus` (ccBatchLaunch); `systemPrompt` is a conversation choice. */
  ccPrompt?: CcPromptOptions;
  codexYolo?: boolean;
  /** Whether the owner Agent runs as the Relay host account; absent is unknown. A host-account-only runtime runs only for 'host'. */
  ownerIsolation?: import('./agent-isolation.js').OwnerIsolation;
  ccModel?: string;
  ccReasoningEffort?: string;
  codexModel?: string;
  codexReasoningEffort?: string;
}

/** How long a finished stream-json run waits for stdout to drain before it is finalized. */
const STREAM_DRAIN_MS = 2_000;

/** CC's own placeholder for a turn that answers nothing; never a reply to deliver. */
const NO_RESPONSE_PLACEHOLDER = 'No response requested.';

/** A reply worth delivering, or undefined for CC's no-response placeholder. */
function deliverableReply(text: string): string | undefined {
  return text.trim() === NO_RESPONSE_PLACEHOLDER ? undefined : text;
}

export interface BatchRunResult {
  runtime: RuntimeId;
  stdout: string;
  stderr: string;
  exitCode: number;
  durationMs: number;
  timedOut: boolean;
  spawnErrorCode?: string;
  spawnErrorMessage?: string;
  /** A fixed, public reason the job may report; never native output. */
  failureReason?: string;
  /** Tool permissions the runtime refused during the run (agy denied_actions). */
  deniedActions?: string[];
  attemptedRuntimes?: RuntimeId[];
  /** Every attempt that failed before this result: its stdout and stderr, and when it ended. */
  failedAttempts?: Array<{ output: string; endedAt: string }>;
  /**
   * The run's last reply alone, without the text of earlier turns that
   * `stdout` joins; undefined when the runtime does not separate it.
   */
  finalText?: string;
  /**
   * What the runtime itself reported as a failure (a stream-json CC run: its
   * own failure events and non-JSON output; a cc-interactive run: its session's
   * synthetic and error entries; a Codex run: nothing beyond stderr), classified instead of `stdout`,
   * which joins the model's and subagents' text.
   */
  failureText?: string;
}

export interface RuntimeFailure {
  reason: 'binary-missing' | 'startup-failure' | 'auth' | 'quota' | 'rate-limit' | 'timeout' | 'context-window' | 'provider-rejection';
  message: string;
  cooldownMs?: number;
}

/** What a CC batch adapter adds to every run: the session WI MCP a conversation also gets. */
export interface CcBatchOptions {
  sessionWiMcp?: CcSessionWiMcp;
}

export interface BatchRuntimeAdapter {
  id: RuntimeId;
  run(input: BatchRunInput): Promise<BatchRunResult>;
  classifyFailure(result: BatchRunResult): RuntimeFailure | null;
}

export interface BatchRuntimeOrchestratorOptions {
  primary?: RuntimeId;
  fallbacks?: RuntimeId[];
  cooldownMs?: number;
  adapters: BatchRuntimeAdapter[];
}

export interface BatchRuntimeOrchestrator {
  run(input: BatchRunInput, preferredRuntimes?: RuntimeId[]): Promise<BatchRunResult>;
  markHealthy(runtime: RuntimeId): void;
  markUnavailable(runtime: RuntimeId, cooldownMs?: number): void;
}

interface CommandSpec {
  runtime: RuntimeId;
  command: string;
  args: string[];
  cwd: string;
  env: NodeJS.ProcessEnv;
  stdinText?: string;
  streamJson?: boolean;
  outputPath?: string;
  cleanupPath?: string;
  /** A bounded CC run's Pi agent directory (leasePiAgentDir): owned by the child, released when it ends. */
  piAgentLease?: PiAgentLease;
  /** CC names its session at launch; Codex prints it in its stderr header. */
  sessionId?: string;
  nativeSession?: ScheduledNativeSession;
}

function buildCleanEnv(): NodeJS.ProcessEnv {
  const env = stripRelaySecrets({ ...process.env });
  // BatchRunInput.env is merged after this, so an explicit caller route still applies.
  stripInheritedProviderRoutingEnv(env);
  return env;
}

/**
 * A declared Relay subscription credential applies to scheduled CC runs the
 * same way it applies to conversation sessions; an explicit caller route wins.
 * The run gets the conversation's Host MCP servers as well, so a scheduled
 * session can declare its WI and use `pulse_work_item`. The owner's
 * `ccPrompt.gitStatus: false` joins the same single `--settings` value and
 * appends `CC_GIT_RULES`, as in a conversation; every run is a new session, so
 * nothing is recorded for a resume (cc-prompt-record.ts).
 */
function ccBatchLaunch(input: BatchRunInput, options: CcBatchOptions): {
  env: NodeJS.ProcessEnv; settingsArgs: string[]; promptArgs: string[]; mcpArgs: string[]; piAgentLease?: PiAgentLease;
} {
  const env = { ...buildCleanEnv(), ...input.env, ...CC_CHILD_ENV };
  const oauthEnvFile = process.env[CC_OAUTH_ENV_FILE];
  const settingsArgs: string[] = [];
  if (oauthEnvFile !== undefined && input.env?.['ANTHROPIC_BASE_URL'] === undefined) {
    const token = readCcSubscriptionToken(oauthEnvFile);
    assertNoCcTokenCopies(env['HOME'], input.workspace);
    applyCcSubscriptionAuth(env, token);
    settingsArgs.push('--settings', ccSubscriptionSettings());
  }
  const noGitStatus = input.ccPrompt?.gitStatus === false;
  if (noGitStatus) mergeCcSettingsArg(settingsArgs, { includeGitInstructions: false });
  mergeCcSettingsArg(settingsArgs, { ...CC_CHILD_SETTINGS, ...ccAgentWorktreeGuardSettings() });
  addCcHostHookSettings(settingsArgs, { evidence: options.sessionWiMcp?.evidenceHook });
  const promptArgs = [...(noGitStatus ? ['--append-system-prompt', CC_GIT_RULES] : []), ...CC_DISALLOWED_TOOL_ARGS];
  let piAgentLease: PiAgentLease | undefined;
  if (input.ccWriteBoundary) {
    piAgentLease = addCcWriteBoundarySettings(settingsArgs, ccWriteRoots({ workspace: input.workspace }),
      { home: env['HOME'], workspace: input.workspace, repoAccess: input.ccRepoAccess, piStateRoot: ccPiStateRoot() });
  }
  try {
    return { env, settingsArgs, promptArgs, mcpArgs: ccHostMcp(options.sessionWiMcp, { scheduled: true }).args, piAgentLease };
  } catch (error) {
    releasePiAgentLease(piAgentLease);
    throw error;
  }
}

/** Delete a run's Pi agent directory; a failure leaves it to the next start's sweep (sweepPiAgentDirs). */
function releasePiAgentLease(lease: PiAgentLease | undefined): void {
  try { lease?.release(); } catch (error) {
    console.warn({ ts: new Date().toISOString(), level: 'warn', module: 'runtime', msg: 'Pi agent directory not released', error: String(error) });
  }
}

/** Codex exec's human-mode header names the thread before the first model turn. */
const CODEX_SESSION_HEADER = /^session id: ([A-Za-z0-9-]{1,128})\r?$/m;
const CODEX_HEADER_LIMIT = 64 * 1024;

/**
 * A scheduled runtime gets the same kind of native session proof as a
 * conversation, keyed by the process the scheduler started, so the core does
 * not depend on reading a shell's environment. Failure to write it is logged
 * and leaves the run unchanged; the proof is removed when the process exits.
 */
export function scheduledSessionProof(run: ScheduledNativeSession | undefined, runtime: 'cc' | 'codex' | 'agy', pid: number | undefined) {
  let written: { path: string; sessionId: string } | undefined;
  let attempted = false;
  const observe = (sessionId: string): void => {
    if (!run || pid === undefined || attempted) return;
    attempted = true;
    captureScheduledSession(runtime, sessionId, run, process.env);
    try {
      const path = observeScheduledSession(pid, sessionId, runtime, run);
      if (path) written = { path, sessionId };
    } catch (error) {
      console.warn({ ts: new Date().toISOString(), level: 'warn', module: 'runtime', job: run.jobId, runtime,
        msg: 'scheduler native session proof unavailable', error: String(error) });
    }
  };
  return {
    observe,
    observeCodexHeader(stderr: string): void {
      if (attempted || stderr.length > CODEX_HEADER_LIMIT) return;
      const match = CODEX_SESSION_HEADER.exec(stderr);
      if (match) observe(match[1]!);
    },
    forget(): void {
      if (!written) return;
      try { forgetNativeSession(written.path, written.sessionId); } catch (error) {
        console.warn({ ts: new Date().toISOString(), level: 'warn', module: 'runtime', job: run?.jobId, runtime,
          msg: 'scheduler native session proof cleanup failed', error: String(error) });
      }
      written = undefined;
    },
  };
}

const CONTEXT_WINDOW_FAILURE_PATTERNS = [
  'context window limit',
  'exceeds the context window',
  'context-window-limit',
  'model_context_window_exceeded',
  'context_length_exceeded',
  'maximum context length',
  'max_output_tokens',
];

function isContextWindowFailureText(text: string): boolean {
  return CONTEXT_WINDOW_FAILURE_PATTERNS.some((pattern) => text.includes(pattern));
}

function providerRejectionMatch(text: string): string | undefined {
  if (text.includes('potentially unsafe or sensitive content')) return 'potentially unsafe or sensitive content';
  if (text.includes('api error: 400') && text.includes('sensitive content')) return 'api error: 400 + sensitive content';
  return undefined;
}

function isProviderRejectionFailureText(text: string): boolean {
  return providerRejectionMatch(text) !== undefined;
}

// Auth/quota exhaustion arrives as a *synthetic* assistant turn: CC emits one
// short text message with stop_reason `stop_sequence` and exits 0. Its exit code
// says nothing; its text does. Observed verbatim in production on 2026-08-05,
// when the daily patrol recorded lastStatus=ok for a run that did no work at all.
// Subscription limits ("hit your 5-hour limit", …) are recognised by
// subscriptionLimitMatch, shared with quota retries and public failure wording.
const AUTH_OR_QUOTA_FAILURE_PATTERNS = [
  'login expired',
  'please run /login',
  'credit balance is too low',
  'oauth token has expired',
  'authentication_error',
];

/** The failure pattern `text` (lower-cased) carries, or undefined. */
function immediateRuntimeFailureMatch(text: string): string | undefined {
  return CONTEXT_WINDOW_FAILURE_PATTERNS.find((pattern) => text.includes(pattern))
    ?? providerRejectionMatch(text)
    ?? subscriptionLimitMatch(text)
    ?? AUTH_OR_QUOTA_FAILURE_PATTERNS.find((pattern) => text.includes(pattern));
}

function isImmediateRuntimeFailureText(text: string): boolean {
  return immediateRuntimeFailureMatch(text) !== undefined;
}

/**
 * A stream-json event CC itself emits to report a failure: its synthetic
 * assistant turn (model `<synthetic>`, or an `error` tag) in the top-level
 * conversation, or an error `result`. An assistant turn written by the model
 * or by a subagent, and a successful result, are work output: their text may
 * quote any failure phrase.
 */
function ccOwnFailureEventText(msg: {
  type?: string; subtype?: string; is_error?: boolean; error?: unknown; errors?: unknown; parent_tool_use_id?: unknown;
  result?: unknown; message?: { model?: string };
}, text: string): string | undefined {
  if (msg.type === 'assistant') {
    if (msg.parent_tool_use_id) return undefined;
    return msg.message?.model === '<synthetic>' || typeof msg.error === 'string' ? text : undefined;
  }
  if (msg.type === 'result' && (msg.is_error === true || (msg.subtype !== undefined && msg.subtype !== 'success'))) {
    // An error result may carry its diagnosis only in `errors` or `error`.
    const errors = Array.isArray(msg.errors) ? msg.errors.slice(0, 5) : msg.errors === undefined ? [] : [msg.errors];
    const parts = [msg.result, ...errors, msg.error].map((value) => nativeErrorText(value))
      .filter((value): value is string => !!value?.trim());
    return parts.length ? parts.join('\n') : `cc result ${msg.subtype ?? 'error'}`;
  }
  return undefined;
}

/** Redacted, then at most `limit` characters on one line, for a log entry. */
function logExcerpt(text: string, limit = 200): string {
  const flat = redactRuntimeDiagnostic(text).replace(/\s+/g, ' ').trim();
  return flat.length > limit ? `${flat.slice(0, limit)}…` : flat;
}

async function runCommand(spec: CommandSpec, timeoutMs: number, beforeAttempt?: () => void): Promise<BatchRunResult> {
  let child: ReturnType<typeof spawnOwnedProcess>;
  try {
    beforeAttempt?.();
    child = spawnOwnedProcess(spec.command, spec.args, {
      cwd: spec.cwd,
      stdio: [spec.stdinText ? 'pipe' : 'ignore', 'pipe', 'pipe'],
      env: spec.env,
    });
  } catch (error) {
    releasePiAgentLease(spec.piAgentLease);
    throw error;
  }
  const startedAt = Date.now();
  // The run owns its Pi agent directory while it lives; one that did not start gives it back now.
  if (child.pid === undefined) releasePiAgentLease(spec.piAgentLease);
  else {
    try { spec.piAgentLease?.adopt(child.pid); } catch (error) {
      console.warn({ ts: new Date().toISOString(), level: 'warn', module: 'runtime', msg: 'Pi agent directory owner not recorded', error: String(error) });
    }
  }
  const proof = scheduledSessionProof(spec.nativeSession, spec.runtime === 'codex' ? 'codex' : 'cc', child.pid);
  if (spec.sessionId) proof.observe(spec.sessionId);

  return new Promise((resolve) => {
    let stdout = '';
    let stderr = '';
    let timedOut = false;
    let finished = false;
    let spawnErrorCode: string | undefined;
    let spawnErrorMessage: string | undefined;
    let failureAbort = false;
    const codexRun = spec.runtime === 'codex';
    // The last reply of a stream-json run: only a successful `result` event counts,
    // never the text of an assistant turn that may be followed by tool calls.
    let finalText: string | undefined;
    // Resolves once the stream-json reader has consumed all of stdout.
    let streamDrained: Promise<void> = Promise.resolve();
    let sigkillTimer: ReturnType<typeof setTimeout> | undefined;
    // What CC itself wrote to stdout as a failure (non-JSON lines, its own
    // failure events); never the model's or a subagent's text.
    let ccFailureText = '';
    // Whether the last `result` event CC emitted was a failure: it decides the run.
    let lastResultFailed = false;
    let terminationRequested = false;
    const logContext = { module: 'runtime', job: spec.nativeSession?.jobId, runtime: spec.runtime, pid: child.pid };

    const requestChildTermination = (reason: Record<string, unknown>): void => {
      if (!terminationRequested) {
        terminationRequested = true;
        console.warn({ ts: new Date().toISOString(), level: 'warn', ...logContext,
          msg: 'terminating runtime child process', signal: 'SIGTERM', ...reason });
      }
      try { child.kill('SIGTERM'); } catch { /* ignore */ }
      if (!sigkillTimer) {
        sigkillTimer = setTimeout(() => {
          try { child.kill('SIGKILL'); } catch { /* ignore */ }
        }, SIGKILL_DELAY_MS);
      }
    };

    const abortForImmediateFailure = (text: string, source: string): void => {
      if (failureAbort) return;
      const pattern = immediateRuntimeFailureMatch(text.toLowerCase());
      if (!pattern) return;
      failureAbort = true;
      requestChildTermination({ mechanism: 'runtime-failure-text', source, pattern, excerpt: logExcerpt(text) });
    };

    const finalize = (exitCode: number): void => {
      if (finished) return;
      finished = true;
      clearTimeout(killTimer);
      if (sigkillTimer) clearTimeout(sigkillTimer);

      let finalStdout = stdout;
      // Set only when the runtime's own last-message file was read.
      let lastMessage: string | undefined;
      if (spec.outputPath) {
        try {
          finalStdout = readFileSync(spec.outputPath, 'utf-8');
          lastMessage = finalStdout;
        } catch {
          finalStdout = stdout;
        }
      }

      if (spec.cleanupPath) {
        rmSync(spec.cleanupPath, { recursive: true, force: true });
      }
      releasePiAgentLease(spec.piAgentLease);
      proof.forget();

      let effectiveExitCode = exitCode;
      // CC's own terminal failure (error_max_turns, is_error) fails the run whatever its text says.
      if (effectiveExitCode === 0 && lastResultFailed) effectiveExitCode = 1;
      // Codex exits non-zero on its own provider failures and writes tool output
      // to stderr; only CC reports them as a zero-exit text turn.
      // A stream-json run is judged by what CC reported, not by the work it wrote.
      const reported = spec.streamJson ? ccFailureText : finalStdout;
      if (effectiveExitCode === 0 && !codexRun && isImmediateRuntimeFailureText(`${stderr}\n${reported}`.toLowerCase())) {
        effectiveExitCode = 1;
      }

      // A stream-json run separates its last reply; an `outputPath` run (Codex) writes only that.
      const lastReply = spec.streamJson ? finalText : lastMessage;
      resolve({
        runtime: spec.runtime,
        stdout: finalStdout,
        stderr,
        exitCode: effectiveExitCode,
        durationMs: Date.now() - startedAt,
        timedOut,
        spawnErrorCode,
        spawnErrorMessage,
        ...(lastReply !== undefined ? { finalText: lastReply } : {}),
        // An `outputPath` run's (Codex's) stdout is its last reply; its own diagnosis is stderr alone.
        ...(spec.streamJson ? { failureText: ccFailureText } : spec.outputPath ? { failureText: '' } : {}),
      });
    };

    const killTimer = setTimeout(() => {
      if (child.exitCode === null && !finished) {
        timedOut = true;
        requestChildTermination({ mechanism: 'timeout', timeoutMs });
      }
    }, timeoutMs);

    if (spec.streamJson && child.stdout) {
      const rl = createInterface({ input: child.stdout });
      streamDrained = new Promise<void>((resolveDrain) => rl.once('close', () => resolveDrain()));
      rl.on('line', (line: string) => {
        const trimmed = line.trim();
        if (!trimmed) return;
        try {
          const msg = JSON.parse(trimmed) as {
            type?: string;
            subtype?: string;
            error_status?: number;
            error?: string;
            errors?: unknown;
            is_error?: boolean;
            parent_tool_use_id?: string | null;
            rate_limit_info?: { status?: string };
            content?: Array<{ type?: string; text?: string }>;
            message?: { model?: string; content?: Array<{ type?: string; text?: string }> };
            result?: string;
          };

          if (spec.runtime === 'cc') observeCcRateLimitEvent(msg);
          const isRateLimitRetry = isRateLimitFailureMessage(msg);

          if (isRateLimitRetry) {
            // Log but do NOT kill — let CC handle 429 retries with its own exponential backoff.
            stderr += `API retry (${msg.error_status ?? '429'}), CC handling internally\n`;
            return;
          }

          if (msg.type === 'assistant') {
            const blocks = msg.message?.content ?? msg.content ?? [];
            const text = Array.isArray(blocks)
              ? blocks
                .filter((block) => block?.type === 'text' && typeof block.text === 'string')
                .map((block) => block.text)
                .join('')
              : '';
            if (text) stdout += text;
            const failure = text ? ccOwnFailureEventText(msg, text) : undefined;
            if (failure) {
              ccFailureText += `${failure}\n`;
              abortForImmediateFailure(failure, 'cc synthetic assistant event');
            }
            return;
          }

          if (msg.type === 'result') {
            const resultText = typeof msg.result === 'string' ? msg.result : undefined;
            finalText = resultText !== undefined && msg.subtype === 'success' && msg.is_error !== true
              ? deliverableReply(resultText) : undefined;
            // A successful result is only delivered; an error result is CC's own diagnosis.
            const failure = ccOwnFailureEventText(msg, resultText ?? '');
            lastResultFailed = failure !== undefined;
            if (failure) {
              ccFailureText += `${failure}\n`;
              // Classification and fallback read stderr: keep the diagnosis there, redacted.
              stderr += `cc error result: ${redactRuntimeDiagnostic(failure)}\n`;
              abortForImmediateFailure(failure, 'cc error result event');
            }
            // A failed result's raw text stays out of stdout, which callers log and deliver.
            if (!stdout && !failure && resultText !== undefined) stdout = resultText;
          }
        } catch {
          stdout += `${trimmed}\n`;
          ccFailureText += `${trimmed}\n`;
          abortForImmediateFailure(trimmed, 'cc non-json stdout');
        }
      });
    } else {
      child.stdout?.on('data', (chunk: Buffer) => {
        stdout += chunk.toString();
      });
    }

    child.stderr?.on('data', (chunk: Buffer) => {
      const text = chunk.toString();
      stderr += text;
      if (spec.runtime === 'codex') proof.observeCodexHeader(stderr);
      if (!codexRun) abortForImmediateFailure(text, 'cc stderr');
    });

    if (spec.stdinText && child.stdin) {
      child.stdin.write(spec.stdinText);
      child.stdin.end();
    }

    child.on('exit', (code, signal) => {
      const exitCode = code ?? (signal ? 1 : 0);
      // 143/137 are what a runtime reports after SIGTERM/SIGKILL; one Relay did not send came from elsewhere.
      if (!terminationRequested && (signal || code === 143 || code === 137)) {
        console.warn({ ts: new Date().toISOString(), level: 'warn', ...logContext,
          msg: 'runtime child process ended by a signal Relay did not send', exitCode: code, signal });
      }
      // stdout may still hold the final events after exit: read them first, but
      // never wait on a pipe a lingering grandchild keeps open.
      let drainTimer: ReturnType<typeof setTimeout> | undefined;
      const drainCap = new Promise<void>((done) => { drainTimer = setTimeout(done, STREAM_DRAIN_MS); drainTimer.unref?.(); });
      void Promise.race([streamDrained, drainCap]).then(() => {
        if (drainTimer) clearTimeout(drainTimer);
        finalize(exitCode);
      });
    });

    child.on('error', (err: NodeJS.ErrnoException) => {
      spawnErrorCode = err.code;
      spawnErrorMessage = err.message;
      finalize(1);
    });
  });
}

function createCcCommand(input: BatchRunInput, options: CcBatchOptions): CommandSpec {
  const launch = ccBatchLaunch(input, options);
  const sessionId = randomUUID();
  const ccModel = typeof input.ccModel === 'string' ? input.ccModel.trim() : '';
  const ccReasoningEffort = typeof input.ccReasoningEffort === 'string' ? input.ccReasoningEffort.trim() : '';
  return {
    runtime: 'cc',
    command: process.env['CLAUDE_BIN'] ?? 'claude',
    args: [
      '-p',
      '--input-format', 'stream-json',
      '--output-format', 'stream-json',
      '--session-id', sessionId,
      '--max-turns', String(input.maxTurns ?? 1000),
      '--dangerously-skip-permissions',
      '--verbose',
      ...(ccModel ? ['--model', resolveClaudeRuntimeModel(ccModel)] : []),
      ...(ccReasoningEffort ? ['--effort', ccReasoningEffort] : []),
      ...launch.settingsArgs,
      ...launch.promptArgs,
      ...launch.mcpArgs,
    ],
    cwd: input.workspace,
    env: launch.env,
    ...(launch.piAgentLease ? { piAgentLease: launch.piAgentLease } : {}),
    sessionId,
    nativeSession: input.nativeSession,
    streamJson: true,
    stdinText: `${JSON.stringify({
      type: 'user',
      message: { role: 'user', content: input.prompt },
      parent_tool_use_id: null,
      session_id: null,
    })}\n`,
  };
}

function createCodexCommand(input: BatchRunInput): CommandSpec {
  const tempDir = mkdtempSync(join(tmpdir(), 'relay-codex-'));
  const outputPath = join(tempDir, 'last-message.txt');
  const permissionArgs = input.codexYolo
    ? ['--dangerously-bypass-approvals-and-sandbox']
    : ['-a', 'never', '-s', 'workspace-write'];
  return {
    runtime: 'codex',
    command: resolvePulseCodexBin(),
    args: [
      ...permissionArgs,
      ...buildPulseCodexModelArgs({
        model: input.codexModel ?? resolvePulseCodexModel(),
        reasoningEffort: input.codexReasoningEffort,
      }),
      // The conversation's Host MCP servers: declare_session_wi and pulse_work_item.
      ...scheduledCodexCoreArguments(),
      '-C', input.workspace,
      'exec',
      '--skip-git-repo-check',
      '--color', 'never',
      '--output-last-message', outputPath,
      '-',
    ],
    cwd: input.workspace,
    env: { ...buildCleanEnv(), ...input.env },
    nativeSession: input.nativeSession,
    stdinText: input.prompt,
    outputPath,
    cleanupPath: tempDir,
  };
}

/**
 * What a failed attempt reported about itself, read for quota resets: its
 * stderr and `failureText`, never the model's or subagents' text where the
 * runtime separates the two.
 */
export function attemptDiagnostics(result: BatchRunResult): string {
  return `${result.failureText ?? result.stdout}\n${result.stderr}`;
}

/**
 * How long a runtime whose subscription limit `text` announced stays skipped:
 * until the announced reset (plus the retry margin), at least the default
 * cooldown; the default when no reset is named.
 */
export function subscriptionCooldownMs(text: string, now: Date): number {
  const resetAt = subscriptionResetAt(text, now);
  return resetAt ? Math.max(DEFAULT_RUNTIME_COOLDOWN_MS, resetAt.getTime() + QUOTA_RETRY_MARGIN_MS - now.getTime())
    : DEFAULT_RUNTIME_COOLDOWN_MS;
}

function classifyGenericFailure(runtime: RuntimeId, result: BatchRunResult): RuntimeFailure | null {
  if (result.timedOut) {
    return { reason: 'timeout', message: `${runtime} timed out`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  if (result.spawnErrorCode) {
    if (result.spawnErrorCode === 'ENOENT' || result.spawnErrorCode === 'EACCES') {
      return { reason: 'binary-missing', message: `${runtime} binary unavailable`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
    }
    return { reason: 'startup-failure', message: `${runtime} spawn failed`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  // A stream-json CC run is classified by what CC reported, never by the model's or subagents' text.
  const reported = `${result.stderr}\n${result.failureText ?? result.stdout}`;
  const text = reported.toLowerCase();
  if (isContextWindowFailureText(text)) {
    return { reason: 'context-window', message: `${runtime} context window exhausted`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  if (isProviderRejectionFailureText(text)) {
    return { reason: 'provider-rejection', message: `${runtime} provider rejected content`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  // A subscription limit names its reset; the runtime stays skipped until then.
  if (subscriptionLimitMatch(text)) {
    return { reason: 'quota', message: `${runtime} quota exhausted`, cooldownMs: subscriptionCooldownMs(reported, new Date()) };
  }

  if (
    text.includes('rate limit') ||
    text.includes('rate_limit') ||
    text.includes('429') ||
    text.includes('overloaded') ||
    // Codex: "Selected model is at capacity. Please try a different model."
    text.includes('at capacity')
  ) {
    return { reason: 'rate-limit', message: `${runtime} rate limited`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  if (
    text.includes('insufficient_quota') ||
    text.includes('quota exceeded') ||
    text.includes('limit exhausted') ||
    text.includes('weekly/monthly') ||
    text.includes('monthly limit') ||
    // Codex: "The usage limit has been reached".
    text.includes('usage limit') ||
    text.includes('"code":"1310"') ||
    text.includes('code=1310')
  ) {
    return { reason: 'quota', message: `${runtime} quota exhausted`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  if (
    text.includes('401') ||
    text.includes('unauthorized') ||
    text.includes('not logged in') ||
    text.includes('login expired') ||
    text.includes('please run /login') ||
    text.includes('authentication') ||
    text.includes('oauth')
  ) {
    return { reason: 'auth', message: `${runtime} auth unavailable`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  if (
    text.includes('unknown option') ||
    text.includes('unrecognized option') ||
    text.includes('unexpected argument') ||
    text.includes('invalid value')
  ) {
    return { reason: 'startup-failure', message: `${runtime} invocation incompatible`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  if (text.includes('incomplete turn')) {
    return { reason: 'startup-failure', message: `${runtime} ended before terminal assistant turn`, cooldownMs: DEFAULT_RUNTIME_COOLDOWN_MS };
  }

  return null;
}

/**
 * A run its owner's write boundary refuses. It is not a runtime failure: no
 * cooldown, no fallback to an unbounded runtime; the job reports the reason.
 */
function boundaryRefusal(runtime: RuntimeId, message: string): BatchRunResult {
  return { runtime, stdout: '', stderr: message, exitCode: 1, durationMs: 0, timedOut: false };
}

export function createCcBatchRuntimeAdapter(options: CcBatchOptions = {}): BatchRuntimeAdapter {
  return {
    id: 'cc',
    run(input) {
      let command: CommandSpec;
      try {
        command = createCcCommand(input, options);
      } catch (error) {
        if (input.ccWriteBoundary) return Promise.resolve(boundaryRefusal('cc', String((error as Error).message)));
        throw error;
      }
      return runCommand(command, input.timeoutMs, input.beforeAttempt);
    },
    classifyFailure(result) {
      return classifyGenericFailure('cc', result);
    },
  };
}

export function createCodexBatchRuntimeAdapter(): BatchRuntimeAdapter {
  return {
    id: 'codex',
    run(input) {
      return runCommand(createCodexCommand(input), input.timeoutMs, input.beforeAttempt);
    },
    classifyFailure(result) {
      return classifyGenericFailure('codex', result);
    },
  };
}

/** Why a scheduled job whose runtime preference puts agy before another runtime does not run. */
export const AGY_MIXED_PREFERENCE_REFUSAL =
  'agy 只能排在作业运行时偏好的最后（agy 失败不再改走其他运行时）；本次未运行';

export function createBatchRuntimeOrchestrator(
  options: BatchRuntimeOrchestratorOptions,
): BatchRuntimeOrchestrator {
  const runtimePriority = resolvePulseRuntimePriority();
  const primary = options.primary ?? runtimePriority[0];
  const fallbacks = options.fallbacks ?? runtimePriority.slice(1);
  const cooldownMs = options.cooldownMs ?? DEFAULT_RUNTIME_COOLDOWN_MS;
  const adapterMap = new Map(options.adapters.map((adapter) => [adapter.id, adapter]));
  const unavailableUntil = new Map<RuntimeId, number>();

  function buildOrder(preferredRuntimes?: RuntimeId[]): RuntimeId[] {
    const raw = preferredRuntimes && preferredRuntimes.length > 0
      ? preferredRuntimes
      : [primary, ...fallbacks];
    const order = [...new Set(raw)].filter((runtimeId) => adapterMap.has(runtimeId));
    const now = Date.now();
    const available = order.filter((runtimeId) => (unavailableUntil.get(runtimeId) ?? 0) <= now);
    const coolingDown = order.filter((runtimeId) => (unavailableUntil.get(runtimeId) ?? 0) > now);
    const ordered = available.length > 0 ? [...available, ...coolingDown] : order;
    // agy takes no failover, so it stays last whatever is cooling down.
    return [...ordered.filter((runtimeId) => runtimeId !== 'agy'), ...ordered.filter((runtimeId) => runtimeId === 'agy')];
  }

  return {
    async run(input, preferredRuntimes) {
      // agy never falls back (its egress failure must surface, not be masked by
      // another runtime), so it may only be the last runtime a job tries.
      const declared = [...new Set(preferredRuntimes ?? [])];
      if (declared.includes('agy') && declared.indexOf('agy') !== declared.length - 1) {
        const failureReason = AGY_MIXED_PREFERENCE_REFUSAL;
        return { runtime: 'agy', stdout: '', stderr: failureReason, exitCode: 1, durationMs: 0, timedOut: false,
          failureReason, attemptedRuntimes: [] };
      }
      const order = buildOrder(preferredRuntimes);
      if (order.length === 0) {
        throw new Error('No batch runtimes configured');
      }

      let lastResult: BatchRunResult | null = null;
      const attempted: RuntimeId[] = [];
      const failedAttempts: Array<{ output: string; endedAt: string }> = [];
      // A non-successful result always carries the attempts that failed before it,
      // so facts they announced (a quota reset) outlive a later fallback failure.
      const finish = (result: BatchRunResult, earlier: Array<{ output: string; endedAt: string }>): BatchRunResult => ({
        ...result, attemptedRuntimes: [...attempted],
        ...(result.exitCode !== 0 && earlier.length ? { failedAttempts: earlier } : {}) });
      const recordFailure = (result: BatchRunResult): void => {
        failedAttempts.push({ output: attemptDiagnostics(result), endedAt: new Date().toISOString() });
      };

      for (const runtimeId of order) {
        const adapter = adapterMap.get(runtimeId);
        if (!adapter) continue;
        // agy runs only for a host-account owner; as a failover target it is
        // passed over for any other owner instead of failing the run with a refusal.
        if (runtimeId === 'agy' && order.length > 1 && input.ownerIsolation !== 'host') continue;

        input.beforeAttempt?.();
        let result = await adapter.run(input);
        attempted.push(runtimeId);

        if (result.exitCode === 0) {
          unavailableUntil.delete(runtimeId);
          return { ...result, attemptedRuntimes: attempted };
        }

        const failure = adapter.classifyFailure(result);
        if (!failure) {
          return finish(result, [...failedAttempts]);
        }

        if (failure.reason === 'rate-limit') {
          unavailableUntil.set(runtimeId, Date.now() + (failure.cooldownMs ?? cooldownMs));
          recordFailure(result);
          lastResult = result;
          continue;
        }

        // Non-rate-limit failure: mark unavailable and try next runtime
        unavailableUntil.set(runtimeId, Date.now() + (failure.cooldownMs ?? cooldownMs));
        recordFailure(result);
        lastResult = result;
      }

      if (!lastResult) {
        throw new Error('No runtime attempt was executed');
      }
      // The last failure is the result itself; the attempts before it ride along.
      return finish(lastResult, failedAttempts.slice(0, -1));
    },

    markHealthy(runtime) {
      unavailableUntil.delete(runtime);
    },

    markUnavailable(runtime, nextCooldownMs = cooldownMs) {
      unavailableUntil.set(runtime, Date.now() + nextCooldownMs);
    },
  };
}

export async function runCcBatch(input: BatchRunInput): Promise<BatchRunResult> {
  return createCcBatchRuntimeAdapter().run(input);
}

// ---------------------------------------------------------------------------
// CC Interactive (PTY bridge) batch adapter
// ---------------------------------------------------------------------------

const INTERACTIVE_SUBMIT_DELAY_MS = 500;
const INTERACTIVE_WARMUP_MS = 5_000;
const INTERACTIVE_POLL_INTERVAL_MS = 500;
const INTERACTIVE_IDLE_TIMEOUT_MS = 5 * 60 * 1000;
const INTERACTIVE_IDLE_TIMEOUT_ENV = 'RELAY_CC_INTERACTIVE_IDLE_TIMEOUT_MS';

const bridgeScriptPath = join(
  dirname(fileURLToPath(import.meta.url)),
  '..',
  'scripts',
  'claude_pty_bridge.py',
);

function getSessionFilePath(workspace: string, sessionId: string): string {
  let resolvedWorkspace = workspace;
  try {
    resolvedWorkspace = realpathSync(workspace);
  } catch { /* use original path */ }
  const cwdEncoded = resolvedWorkspace.replace(/[^A-Za-z0-9_-]/g, '-');
  return join(process.env['HOME'] ?? '', '.claude', 'projects', cwdEncoded, `${sessionId}.jsonl`);
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function getCcInteractiveIdleTimeoutMs(totalTimeoutMs: number): number {
  const configured = Number(process.env[INTERACTIVE_IDLE_TIMEOUT_ENV]);
  const idleTimeoutMs = Number.isFinite(configured) && configured > 0
    ? configured
    : INTERACTIVE_IDLE_TIMEOUT_MS;
  return Math.min(idleTimeoutMs, totalTimeoutMs);
}

function getFileProgressSignature(path: string): string {
  try {
    const stats = statSync(path);
    return `${stats.size}:${stats.mtimeMs}`;
  } catch {
    return '';
  }
}

export interface InteractiveRunOutcome {
  stdout: string;
  terminal: boolean;
  sawAssistant: boolean;
  lastStopReason?: string | null;
  pendingToolUseIds: string[];
  /** Text of the last terminal assistant entry (end_turn/stop_sequence), or the `result` entry. */
  finalText?: string;
  /** CC's own failure entries (synthetic or API-error assistant turns, error results), one per line; never the model's reply. */
  failureText: string;
}

export function extractInteractiveRunOutcome(jsonlPath: string, afterTimestamp: number): InteractiveRunOutcome {
  let content: string;
  try {
    content = readFileSync(jsonlPath, 'utf-8');
  } catch {
    return {
      stdout: '',
      terminal: false,
      sawAssistant: false,
      pendingToolUseIds: [],
      failureText: '',
    };
  }
  const parts: string[] = [];
  const failures: string[] = [];
  const toolUseIds = new Set<string>();
  const toolResultIds = new Set<string>();
  let terminal = false;
  let sawAssistant = false;
  let lastStopReason: string | null | undefined;
  let finalText: string | undefined;

  for (const line of content.split('\n')) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      const entry = JSON.parse(trimmed);
      // Only consider entries after our prompt was sent
      if (entry.timestamp && new Date(entry.timestamp).getTime() < afterTimestamp) continue;
      if (entry.type === 'assistant' && Array.isArray(entry.message?.content)) {
        sawAssistant = true;
        lastStopReason = entry.message?.stop_reason;
        let hasText = false;
        const texts: string[] = [];
        for (const block of entry.message.content) {
          if (block.type === 'text' && typeof block.text === 'string') {
            parts.push(block.text);
            texts.push(block.text);
            hasText = hasText || block.text.length > 0;
          } else if (block.type === 'tool_use' && typeof block.id === 'string') {
            toolUseIds.add(block.id);
          }
        }
        // CC writes its own notices (subscription limit, login, API error) as synthetic turns.
        if (!entry.isSidechain && (entry.message?.model === '<synthetic>' || entry.isApiErrorMessage === true
          || typeof entry.error === 'string')) failures.push(texts.join(''));
        if ((lastStopReason === 'end_turn' || lastStopReason === 'stop_sequence') && hasText) {
          terminal = true;
          finalText = deliverableReply(texts.join(''));
        }
      } else if (entry.type === 'user' && Array.isArray(entry.message?.content)) {
        for (const block of entry.message.content) {
          if (block.type === 'tool_result' && typeof block.tool_use_id === 'string') {
            toolResultIds.add(block.tool_use_id);
          }
        }
      } else if (entry.type === 'result' && typeof entry.result === 'string') {
        parts.push(entry.result);
        // Only a successful result is a reply to deliver; a failed one is not.
        const succeeded = entry.subtype === 'success' && entry.is_error !== true;
        finalText = succeeded ? deliverableReply(entry.result) : undefined;
        if (!succeeded) failures.push(entry.result);
        terminal = true;
      }
    } catch {
      // skip malformed lines
    }
  }

  const pendingToolUseIds = [...toolUseIds].filter((id) => !toolResultIds.has(id));
  return {
    stdout: parts.join('\n'),
    terminal,
    sawAssistant,
    lastStopReason,
    pendingToolUseIds,
    ...(finalText !== undefined ? { finalText } : {}),
    failureText: failures.filter((text) => text.trim()).join('\n'),
  };
}

export function createCcInteractiveBatchRuntimeAdapter(options: CcBatchOptions = {}): BatchRuntimeAdapter {
  return {
    id: 'cc-interactive',
    async run(input: BatchRunInput): Promise<BatchRunResult> {
      const startedAt = Date.now();
      const sessionId = randomUUID();
      const jsonlPath = getSessionFilePath(input.workspace, sessionId);
      const claudeBin = process.env['CLAUDE_BIN'] ?? 'claude';
      // --bare skips every settings hook, so the file-tool half of the boundary would not run.
      if (input.ccWriteBoundary) {
        return boundaryRefusal('cc-interactive', 'CC write boundary refused: the interactive batch runs with --bare, which skips hooks');
      }
      const { env, settingsArgs, promptArgs, mcpArgs } = ccBatchLaunch(input, options);

      input.beforeAttempt?.();
      const child = cpSpawn('python3', [
        bridgeScriptPath,
        claudeBin,
        '--session-id', sessionId,
        '--bare',
        '--permission-mode', 'bypassPermissions',
        ...settingsArgs,
        ...promptArgs,
        // --bare skips MCP discovery; servers named here still start.
        ...mcpArgs,
      ], {
        cwd: input.workspace,
        stdio: ['pipe', 'pipe', 'pipe'],
        env,
      });
      // The PTY bridge is the launcher; CC is its direct child.
      const proof = scheduledSessionProof(input.nativeSession, 'cc', child.pid);
      proof.observe(sessionId);

      let stderr = '';
      let finished = false;
      let timedOut = false;
      let spawnErrorCode: string | undefined;
      let spawnErrorMessage: string | undefined;
      let submitTimer: ReturnType<typeof setTimeout> | undefined;
      let pollTimer: ReturnType<typeof setInterval> | undefined;
      let sigkillTimer: ReturnType<typeof setTimeout> | undefined;
      let terminalStopRequested = false;
      let terminationRequested = false;
      let lastProgressSignature = '';
      let lastProgressAt = Date.now();

      const requestChildTermination = (reason: Record<string, unknown>): void => {
        if (terminationRequested) return;
        terminationRequested = true;
        console.warn({ ts: new Date().toISOString(), level: 'warn', module: 'runtime', job: input.nativeSession?.jobId,
          runtime: 'cc-interactive', pid: child.pid, msg: 'terminating runtime child process', signal: 'SIGTERM', ...reason });
        try { child.kill('SIGTERM'); } catch { /* ignore */ }
        if (!sigkillTimer) {
          sigkillTimer = setTimeout(() => {
            try { child.kill('SIGKILL'); } catch { /* ignore */ }
          }, SIGKILL_DELAY_MS);
        }
      };

      const finalize = (exitCode: number): BatchRunResult => {
        if (finished) return result;
        finished = true;
        clearTimeout(killTimer);
        if (submitTimer) clearTimeout(submitTimer);
        if (pollTimer) clearInterval(pollTimer);
        if (sigkillTimer) clearTimeout(sigkillTimer);
        proof.forget();
        const outcome = extractInteractiveRunOutcome(jsonlPath, promptSentAt);
        const stdout = outcome.stdout;
        // SIGTERM (143) is expected — we kill the process after getting a response.
        // Only terminal assistant turns count as success. A process can exit 0
        // after a partial tool_use turn; treating that as success drops work.
        let effectiveExitCode = ((exitCode === 143 || terminalStopRequested) && stdout && outcome.terminal && !timedOut) ? 0 : exitCode;
        if (!timedOut && effectiveExitCode === 0 && !outcome.terminal) {
          effectiveExitCode = 1;
          const detail = outcome.pendingToolUseIds.length > 0
            ? `pending tool_use ids: ${outcome.pendingToolUseIds.join(',')}`
            : `last stop_reason: ${outcome.lastStopReason ?? 'none'}`;
          stderr += `cc-interactive incomplete turn: ${detail}\n`;
        }
        // Judged by what CC reported, never by the model's reply (which may quote a notice).
        if (!timedOut && effectiveExitCode === 0 && isImmediateRuntimeFailureText(`${stderr}\n${outcome.failureText}`.toLowerCase())) {
          effectiveExitCode = 1;
        }
        result = {
          runtime: 'cc-interactive',
          stdout,
          stderr,
          exitCode: effectiveExitCode,
          durationMs: Date.now() - startedAt,
          timedOut,
          spawnErrorCode,
          spawnErrorMessage,
          ...(outcome.finalText !== undefined ? { finalText: outcome.finalText } : {}),
          failureText: outcome.failureText,
        };
        return result;
      };

      let result: BatchRunResult = {
        runtime: 'cc-interactive',
        stdout: '',
        stderr,
        exitCode: 1,
        durationMs: 0,
        timedOut: false,
      };

      const killTimer = setTimeout(() => {
        if (!finished) {
          timedOut = true;
          requestChildTermination({ mechanism: 'timeout', timeoutMs: input.timeoutMs });
        }
      }, input.timeoutMs);

      child.stderr?.on('data', (chunk: Buffer) => {
        stderr += chunk.toString();
      });

      child.on('error', (err: NodeJS.ErrnoException) => {
        spawnErrorCode = err.code;
        spawnErrorMessage = err.message;
        finalize(1);
      });

      child.on('exit', (code, signal) => {
        const exitCode = code ?? (signal === 'SIGTERM' ? 143 : signal === 'SIGKILL' ? 137 : 1);
        finalize(exitCode);
      });

      // Wait for CC to warm up, then send prompt
      let promptSentAt = Date.now();

      // Warmup — let CC initialize the session
      await sleep(INTERACTIVE_WARMUP_MS);
      if (finished) return result;

      // Write prompt in chunks — PTY master drops large single writes
      const PTY_CHUNK_SIZE = 512;
      if (child.stdin && !child.killed) {
        promptSentAt = Date.now();
        const buf = Buffer.from(input.prompt, 'utf-8');
        for (let offset = 0; offset < buf.length; offset += PTY_CHUNK_SIZE) {
          const chunk = buf.subarray(offset, Math.min(offset + PTY_CHUNK_SIZE, buf.length));
          child.stdin.write(chunk);
          // Tiny pause between chunks to let PTY drain
          if (offset + PTY_CHUNK_SIZE < buf.length) {
            await sleep(10);
          }
        }

        // Delayed Enter (submit semantics)
        submitTimer = setTimeout(() => {
          if (!finished && child.stdin && !child.killed) {
            child.stdin.write('\r');
          }
        }, INTERACTIVE_SUBMIT_DELAY_MS);
      }

      lastProgressSignature = getFileProgressSignature(jsonlPath);
      lastProgressAt = Date.now();
      const idleTimeoutMs = getCcInteractiveIdleTimeoutMs(input.timeoutMs);

      pollTimer = setInterval(() => {
        if (finished) return;
        const progressSignature = getFileProgressSignature(jsonlPath);
        if (progressSignature && progressSignature !== lastProgressSignature) {
          lastProgressSignature = progressSignature;
          lastProgressAt = Date.now();
        }
        const outcome = extractInteractiveRunOutcome(jsonlPath, promptSentAt);
        if (outcome.terminal) {
          terminalStopRequested = true;
          requestChildTermination({ mechanism: 'terminal-turn' });
          return;
        }
        const failurePattern = outcome.failureText ? immediateRuntimeFailureMatch(outcome.failureText.toLowerCase()) : undefined;
        if (failurePattern) {
          requestChildTermination({ mechanism: 'runtime-failure-text', source: 'cc-interactive jsonl', pattern: failurePattern });
          return;
        }
        if (Date.now() - lastProgressAt >= idleTimeoutMs) {
          timedOut = true;
          stderr += `cc-interactive idle timeout: no jsonl progress for ${idleTimeoutMs}ms\n`;
          requestChildTermination({ mechanism: 'idle-timeout', idleTimeoutMs });
        }
      }, INTERACTIVE_POLL_INTERVAL_MS);

      // Wait for process to exit (CC --bare usually exits on its own; polling
      // only intervenes after terminal output, known provider failures, or idle stalls).
      return new Promise((resolve) => {
        child.on('exit', () => {
          resolve(result);
        });
      });
    },
    classifyFailure(result) {
      return classifyGenericFailure('cc-interactive', result);
    },
  };
}

/**
 * The runtimes a scheduled job tries in order. A job may fail over to every
 * other batch runtime after its own preference, so a model quota or outage on
 * one does not lose the run: Claude (cc), Codex (codex), and last agy (Gemini),
 * which never fails over itself. `strict` keeps exactly the declared runtimes
 * (heterogeneous review pairs depend on that). A job without a preference
 * starts from the platform priority and still fails over.
 */
export function failoverRuntimes(preference: RuntimeId[] | undefined, strict: boolean): RuntimeId[] | undefined {
  // A job that names agy runs exactly what it declared: agy takes no failover.
  if (strict || preference?.includes('agy')) return preference;
  const batch: RuntimeId[] = [...new Set<RuntimeId>([...resolvePulseRuntimePriority(), 'codex', 'cc', 'agy'])];
  const declared = preference ?? [];
  return [...declared, ...batch.filter((runtime) => !declared.includes(runtime))];
}
