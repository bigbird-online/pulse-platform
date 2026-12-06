import { it, expect, vi } from 'vitest';
import { mkdtempSync, rmSync, unlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { persistQueuedTurns, replayPendingTurns } from '../src/shutdown-interrupts.js';
import { humanMessageProof } from '../src/collaboration-capture.js';
import { annotatedHumanMessage, humanInputsDir } from '../src/scl-human-decision.js';
import type { PersistedSession, StreamJsonMessage } from '../src/types.js';

function memoryState(poolKey: string) {
  const sessions: Record<string, PersistedSession> = { [poolKey]: { poolKey, agentId: 'pulse', sessionId: 's', lastActivity: 1, status: 'active' } as PersistedSession };
  return { getSession: (key: string) => sessions[key], getAllSessions: () => sessions,
    updateSession: (key: string, patch: Partial<PersistedSession>) => { sessions[key] = { ...sessions[key]!, ...patch }; }, flush: () => {} };
}

async function replayWithCustody(readable: boolean) {
  const root = mkdtempSync(join(tmpdir(), 'relay-replay-proof-'));
  try {
    vi.stubEnv('SCL_HUMAN_DECISION_KEY_FILE', join(root, 'key'));
    vi.stubEnv('PULSE_CORE_HUMAN_INPUTS', join(root, 'human-inputs'));
    const env = process.env;
    const poolKey = 'eric:pulse';
    const message = annotatedHumanMessage('/compact 只留结论', { channel: 'feishu', eventId: 'evt-1', humanRef: 'eric', message: '/compact 只留结论' }, poolKey, env);
    const proof = humanMessageProof(message)!;
    expect(proof.ref).toMatch(/^[a-f0-9]{64}$/);
    const state = memoryState(poolKey);
    // Same process: the record keeps the very message object, its WeakMap proof included.
    persistQueuedTurns(state, [{ tenantId: poolKey, runtime: 'cc', queuedAt: 1, seq: 1, message }], 2);
    if (!readable) unlinkSync(join(humanInputsDir(env), proof.ref + '.json'));
    const replayed: StreamJsonMessage[] = [];
    await replayPendingTurns(state, poolKey, async (sent, submit) => { submit?.onAccepted?.(); replayed.push(sent); });
    expect(replayed).toHaveLength(1);
    expect(replayed[0]).not.toBe(message);
    expect(replayed[0].content).toBe(message.content);
    expect(humanMessageProof(replayed[0])).toEqual(readable ? proof : undefined);
  } finally {
    vi.unstubAllEnvs();
    rmSync(root, { recursive: true, force: true });
  }
}
it('a same-process replay sends a new message object, its proof bound when custody is readable', () => replayWithCustody(true));
it('a same-process replay with custody no longer readable sends a new object without a proof, its text unchanged', () => replayWithCustody(false));
