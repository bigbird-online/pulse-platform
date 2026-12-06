/**
 * A session's current WI, read from the pointer ComputeCost's evidence writer
 * keeps (ComputeCost/pulse_compute_cost/wi_evidence.py `current_path`,
 * `pulse_wi_current/v1`): each accepted main-thread declaration replaces it,
 * a sub-agent's never does. A declaration carries over until the next one.
 *
 * The writer runs in the CC hook under the Agent's HOME, Relay under its own;
 * both resolve the root from the system account's home (`userInfo()` here,
 * `pwd` there), never from HOME, so they name the same directory. A session id
 * that is not a UUID names no file and is never joined into a path.
 */
import { readFileSync } from 'node:fs';
import { userInfo } from 'node:os';
import { join } from 'node:path';

export const CURRENT_SCHEMA = 'pulse_wi_current/v1';
export const SESSION_ID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;
const DECLARED = /^(?:wi_\d{8}_\d{3}|none)$/;

/** ComputeCost wi_evidence.default_root(). */
export function wiEvidenceRoot() {
  return join(userInfo().homedir, '.local/state/pulse/compute-cost/wi-evidence');
}

/** The pointer file, or undefined for a session id that names none. */
export function currentPath(sessionId, root = wiEvidenceRoot(), runtime = 'cc') {
  return typeof sessionId === 'string' && SESSION_ID.test(sessionId) ? join(root, 'current', runtime, `${sessionId}.json`) : undefined;
}

/** The WI (or 'none') the session last declared on its main thread; undefined when it never did or the pointer is unreadable. */
export function sessionCurrentWi(sessionId, root = wiEvidenceRoot(), runtime = 'cc') {
  const path = currentPath(sessionId, root, runtime);
  if (!path) return undefined;
  try {
    const pointer = JSON.parse(readFileSync(path, 'utf8'));
    if (pointer?.schema !== CURRENT_SCHEMA || pointer.session_id !== sessionId || !DECLARED.test(pointer.wi ?? '')) return undefined;
    return pointer.wi;
  } catch {
    return undefined;
  }
}
