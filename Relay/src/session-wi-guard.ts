/**
 * Mechanical WI-declaration guard for agents with `sessionWiGuard` enabled.
 *
 * A reminder line enters the prompt of a request that needs a declaration, except a Relay
 * delivery marked as naming the WI to declare (NAMED_REQUEST_WI). CC: a declaration carries over until the next one,
 * so only a session without a current WI (ComputeCost's pointer, runtime/session-wi-current.mjs) is reminded, and a
 * PreToolUse hook denies listed write operations while the session transcript's latest main-chain declaration is
 * missing or `none` (the pointer only decides the reminder); Codex: until the thread
 * rollout holds a declaration; Pi: every new prompt. Relay keeps no declaration state of its own.
 *
 * Every Relay CC session, guarded or not, also registers ComputeCost's PostToolUse
 * hook that records each WI call as a switch point (`ccHostHooks`).
 */
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { StreamJsonMessage } from './types.js';

/** A trigger only: the rule itself is the declaration tool's own (MCP instructions or tool description). The line when the session's latest WI is unknown. */
export const SESSION_WI_REMINDER = '[Relay] 本请求尚未调用 declare_session_wi 声明归属。';

/** The tools runtime/cc-session-wi-guard.mjs judges (Agent: a marked dispatch); all other tools never reach the hook. */
export const GUARD_MATCHER = 'Bash|mcp__pulse__pulse_work_item|Agent';
const GUARD_SCRIPT = join(dirname(fileURLToPath(import.meta.url)), '..', 'runtime', 'cc-session-wi-guard.mjs');

export function shellQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

function messageText(message: StreamJsonMessage): string {
  const content = message.content;
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  return content.map(block => (block && typeof block === 'object' && (block as { type?: unknown }).type === 'text'
    ? String((block as { text?: unknown }).text ?? '') : '')).join('');
}

/** The reminder line; it names `lastWi`, the session's latest WI, when Relay knows one. */
export function sessionWiReminder(lastWi?: string): string {
  return lastWi ? `[Relay] 本请求尚未声明归属（本会话最近归属 ${lastWi}；同一工作就再声明它）。` : SESSION_WI_REMINDER;
}

/**
 * The message field a Relay delivery sets, at the point Relay writes it, to the
 * WI its text tells the agent to declare (contract, contract answer, deadline
 * reminder, PR result, scheduled wake, session continuation card). Channels
 * build human messages without it, so a human pasting such a card still gets
 * the reminder; the text itself is never parsed.
 */
export const NAMED_REQUEST_WI = 'relay_named_request_wi';
const WI = /^wi_\d{8}_\d{3}$/;

/** The delivery marked as naming `wi`; unchanged without one. */
export function namingRequestWi<T extends StreamJsonMessage>(message: T, wi: string | undefined): T {
  return wi && WI.test(wi) ? { ...message, [NAMED_REQUEST_WI]: wi } : message;
}

export function namesRequestWi(message: StreamJsonMessage): boolean {
  const wi = message[NAMED_REQUEST_WI];
  return typeof wi === 'string' && WI.test(wi);
}

/**
 * Append the reminder as the prompt's last line. Slash commands stay intact and
 * a delivery marked as naming its WI gets none. `lastWi`: see ContextRolloverHints.declared
 * (CC print mode only; Codex and Pi pass none).
 */
export function withSessionWiReminder(message: StreamJsonMessage, lastWi?: string): StreamJsonMessage {
  if (messageText(message).trimStart().startsWith('/') || namesRequestWi(message)) return message;
  const reminder = sessionWiReminder(lastWi);
  const content = message.content;
  if (Array.isArray(content)) return { ...message, content: [...content, { type: 'text', text: reminder }] };
  return { ...message, content: `${content ?? ''}\n\n${reminder}` };
}

/** The WI calls ComputeCost's evidence hook (runtime/cc-wi-evidence-hook.py) records. */
export const EVIDENCE_MATCHER = 'mcp__pulse-request-purpose__declare_session_wi|mcp__pulse__pulse_work_item';

/**
 * The CC hooks of a Relay CC session: the PreToolUse write guard with `guard`
 * (the Agent's `sessionWiGuard`), and the PostToolUse/PostToolUseFailure evidence hook whenever
 * `evidence`, its command line (CcSessionWiMcp.evidenceHook), is given.
 */
export function ccHostHooks(options: { guard?: boolean; evidence?: string }, node: string = process.execPath): Record<string, unknown[]> {
  const hooks: Record<string, unknown[]> = {};
  if (options.guard) {
    hooks['PreToolUse'] = [{
      matcher: GUARD_MATCHER,
      hooks: [{ type: 'command', command: `${shellQuote(node)} ${shellQuote(GUARD_SCRIPT)}`, timeout: 10 }],
    }];
  }
  if (options.evidence) {
    // CC hands error results to PostToolUseFailure; the hook records those as not ok.
    for (const event of ['PostToolUse', 'PostToolUseFailure']) {
      hooks[event] = [{ matcher: EVIDENCE_MATCHER, hooks: [{ type: 'command', command: options.evidence, timeout: 10 }] }];
    }
  }
  return hooks;
}

/**
 * Merge a settings fragment into CC's single `--settings` value: hook groups are
 * appended per event, `env` variables are added over the existing ones, and
 * every other key, `sandbox` included, is replaced by the fragment's value. Inline JSON is merged; a settings file path is the
 * tenant's own user settings, which CC loads anyway as its user source, so the
 * path is replaced by the inline value.
 */
export function mergeCcSettingsArg(args: string[], fragment: Record<string, unknown>): void {
  const index = args.lastIndexOf('--settings');
  const present = index >= 0 && index + 1 < args.length;
  const settings = present && args[index + 1].trimStart().startsWith('{')
    ? JSON.parse(args[index + 1]) as Record<string, unknown> : {};
  const merged: Record<string, unknown> = { ...settings };
  for (const [key, value] of Object.entries(fragment)) {
    if (key === 'hooks') {
      const existing = (settings['hooks'] ?? {}) as Record<string, unknown[]>;
      const hooks: Record<string, unknown[]> = { ...existing };
      for (const [event, groups] of Object.entries(value as Record<string, unknown[]>)) hooks[event] = [...(existing[event] ?? []), ...groups];
      merged['hooks'] = hooks;
    } else if (key === 'env') {
      merged['env'] = { ...(settings['env'] as Record<string, unknown> | undefined), ...(value as Record<string, unknown>) };
    } else {
      merged[key] = value;
    }
  }
  if (present) args[index + 1] = JSON.stringify(merged);
  else args.push('--settings', JSON.stringify(merged));
}

/** Add `ccHostHooks` to CC's single `--settings` value; nothing when there are none. */
export function addCcHostHookSettings(args: string[], options: { guard?: boolean; evidence?: string }, node: string = process.execPath): void {
  const hooks = ccHostHooks(options, node);
  if (Object.keys(hooks).length) mergeCcSettingsArg(args, { hooks });
}

/** Codex declares once per session: a completed successful call in the rollout counts. */
export function codexSessionDeclared(rollout: Buffer | string | undefined): boolean {
  if (!rollout) return false;
  for (const line of rollout.toString().split('\n')) {
    if (!line.includes('declare_session_wi')) continue;
    try {
      const row = JSON.parse(line) as { type?: unknown; payload?: { type?: unknown; item?: Record<string, unknown> } };
      const item = row.payload?.item;
      if (row.type === 'event_msg' && row.payload?.type === 'item_completed' && item?.['type'] === 'McpToolCall'
          && item['server'] === 'pulse-request-purpose' && item['tool'] === 'declare_session_wi'
          && item['status'] === 'completed' && (item['result'] as { isError?: unknown } | undefined)?.isError === false) {
        return true;
      }
    } catch { /* an incomplete line is no declaration */ }
  }
  return false;
}
