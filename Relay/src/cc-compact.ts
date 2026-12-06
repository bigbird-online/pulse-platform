/**
 * An Agent's request to compact its own CC print session (`request_compact`,
 * ComputeCost mcp_request_purpose with `--request-compact`).
 *
 * The MCP server knows no session, and a subagent shares the server with the
 * main thread, so the request is read from the CC stream by structure, never
 * from the tool's result text: a main-thread `tool_use` of the exact prefixed
 * name (`parent_tool_use_id` empty: pool.ts observeContextAttempt reads the
 * same field), paired with a main-thread `tool_result` of the same id that is
 * not `is_error` (block shapes as work-process-events.ts ccToolUses and
 * publicWorkEvents read them). The turn's own successful `result` (shape as
 * pool.ts observeContextAttempt commits occupancy) hands it over; a
 * `compact_boundary` after it drops it. One state per CC process (the pool
 * keeps it in a WeakMap keyed by the process), cleared as each turn attempt begins.
 *
 * The note is one line: whether CC print mode keeps a second line of
 * `/compact` arguments is unverified, so Relay accepts only one line.
 */
import { CC_COMPACT_TOOL } from './cc-session-wi-mcp.js';
import { fencedInternalTurn, internalTurnTarget } from './internal-turn-fence.js';
import type { StreamJsonMessage } from './types.js';

export const COMPACT_NOTE_MAX = 2000;
/** The compact turn's own field: the process's compaction count when the request was confirmed, and the session that confirmed it. */
const COMPACT_TURN = 'relay_compact_turn';
/** The continuation turn's own field: the session whose requested compaction it follows. */
const CONTINUE_TURN = 'relay_compact_continue';
/** What the continuation turn tells the Agent; it is a Host delivery, not a human message. */
export const COMPACT_CONTINUE_PROMPT = '[Host 提醒，不是人类消息：本会话已按你的 request_compact 压缩完毕。'
  + '接着做压缩前手上的事（以压缩摘要里的 WI、检查点和下一步为准）；没有未完成的事就一句话说明并结束本轮。]';

export interface CompactRequest { note: string; sessionId?: string }
export interface CompactRequestState {
  /** Main-thread calls waiting for their result, by tool_use id. */
  calls: Map<string, CompactRequest>;
  /** The latest call whose own result came back clean. */
  confirmed?: CompactRequest;
}

export function compactRequestState(): CompactRequestState {
  return { calls: new Map() };
}

/** One line of at most COMPACT_NOTE_MAX code points, counted as the server (Python) counts them; undefined otherwise. */
export function compactNote(value: unknown): string | undefined {
  if (value === undefined) return '';
  if (typeof value !== 'string' || [...value].length > COMPACT_NOTE_MAX) return undefined;
  // eslint-disable-next-line no-control-regex
  return /[\u0000-\u001f\u007f-\u009f\u2028\u2029]/.test(value) ? undefined : value;
}

type Block = { type?: unknown; id?: unknown; name?: unknown; input?: unknown; tool_use_id?: unknown; is_error?: unknown };

function mainThreadBlocks(msg: StreamJsonMessage): Block[] {
  if ((msg as { parent_tool_use_id?: unknown }).parent_tool_use_id) return [];
  const content = (msg.message as { content?: unknown } | undefined)?.content;
  return Array.isArray(content) ? content.filter((b): b is Block => typeof b === 'object' && b !== null) : [];
}

/** Read one CC stream record into the process's request state. */
export function observeCompactRequest(state: CompactRequestState, msg: StreamJsonMessage): void {
  if (msg.type === 'system' && msg.subtype === 'compact_boundary') {
    state.calls.clear();
    state.confirmed = undefined;
    return;
  }
  const sessionId = typeof msg.session_id === 'string' && msg.session_id ? msg.session_id : undefined;
  if (msg.type === 'assistant') {
    for (const block of mainThreadBlocks(msg)) {
      if (block.type !== 'tool_use' || block.name !== CC_COMPACT_TOOL || typeof block.id !== 'string') continue;
      const note = compactNote((block.input as { note?: unknown } | undefined)?.note);
      if (note !== undefined) state.calls.set(block.id, { note, ...(sessionId ? { sessionId } : {}) });
    }
  } else if (msg.type === 'user') {
    for (const block of mainThreadBlocks(msg)) {
      if (block.type !== 'tool_result' || typeof block.tool_use_id !== 'string') continue;
      const pending = state.calls.get(block.tool_use_id);
      if (!pending) continue;
      state.calls.delete(block.tool_use_id);
      if (block.is_error !== true) state.confirmed = pending;
    }
  }
}

/** At a turn's result: the confirmed request if the result is a full success; the state is emptied either way. */
export function takeCompactRequest(state: CompactRequestState, result: StreamJsonMessage): CompactRequest | undefined {
  if (result.type !== 'result') return undefined;
  const confirmed = state.confirmed;
  state.calls.clear();
  state.confirmed = undefined;
  // Only a fully parsed success: a salvaged line (stream.ts) closes the turn but lost is_error.
  if (!confirmed || result.salvaged === true || result.subtype !== 'success' || result.is_error !== false) return undefined;
  return confirmed;
}

/**
 * The control turn that runs `/compact <note>` in the process that confirmed
 * the request, fenced to its session and to that process instance, and to its
 * compaction count then.
 */
export function compactTurn(request: { note: string; sessionId: string; instance: string; boundaries: number }): StreamJsonMessage {
  const message: StreamJsonMessage = { type: 'human', content: request.note ? `/compact ${request.note}` : '/compact',
    delivery_visibility: 'control', [COMPACT_TURN]: { boundaries: request.boundaries, session: request.sessionId } };
  return fencedInternalTurn(message, [request.sessionId], undefined, request.instance);
}

/**
 * The turn that tells the Agent to go on after its requested compaction completed: a public Host
 * delivery, so its reply reaches the conversation's channel like any turn's, fenced to the session
 * and process instance that compacted. One per compaction (pool.ts observeCompactDone).
 */
export function compactContinueTurn(done: { sessionId: string; instance: string }): StreamJsonMessage {
  const message: StreamJsonMessage = { type: 'human', content: COMPACT_CONTINUE_PROMPT, [CONTINUE_TURN]: { session: done.sessionId } };
  return fencedInternalTurn(message, [done.sessionId], undefined, done.instance);
}

export function isCompactContinueTurn(message: StreamJsonMessage | undefined): boolean {
  const field = message?.[CONTINUE_TURN] as { session?: unknown } | undefined;
  return typeof field?.session === 'string';
}

/**
 * A Host turn of a requested compaction: the compact turn or its continuation. Neither carries a
 * human request, so a shutdown while one runs records no interrupted user turn and no wake-up.
 */
export function isCompactHostTurn(message: StreamJsonMessage | undefined): boolean {
  return isCompactTurn(message) || isCompactContinueTurn(message);
}

/** The one log line of a continuation turn that will not run, with the session that compacted. */
export function warnCompactContinueDropped(tenantId: string, message: StreamJsonMessage, reason: string): void {
  console.warn({ ts: new Date().toISOString(), level: 'warn', tenant: tenantId,
    session: (message[CONTINUE_TURN] as { session?: string }).session, msg: 'compact continuation dropped', reason });
}

/** The one log line of a confirmed request that will not run as `/compact`. */
export function warnCompactDropped(tenantId: string, sessionId: string | undefined, reason: string): void {
  console.warn({ ts: new Date().toISOString(), level: 'warn', tenant: tenantId, session: sessionId,
    msg: 'request_compact dropped', reason });
}

export function isCompactTurn(message: StreamJsonMessage | undefined): boolean {
  return compactTurnBoundaries(message) !== undefined;
}

/**
 * The session whose confirmed request the compact turn carries, for the drop log: its own field, or
 * for a turn recorded without it, the session its fence names. Undefined for any other message.
 */
export function compactTurnSession(message: StreamJsonMessage | undefined): string | undefined {
  if (!isCompactTurn(message)) return undefined;
  const field = message![COMPACT_TURN] as { session?: unknown };
  return typeof field.session === 'string' ? field.session : internalTurnTarget(message!)?.[0];
}

/** The compaction count the compact turn was fenced to; undefined for any other message. */
export function compactTurnBoundaries(message: StreamJsonMessage | undefined): number | undefined {
  const field = message?.[COMPACT_TURN] as { boundaries?: unknown } | undefined;
  return typeof field?.boundaries === 'number' ? field.boundaries : undefined;
}
