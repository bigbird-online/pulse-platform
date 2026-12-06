/**
 * Across the gate and Relay: the real collab-inbox gate asks a real collaboration
 * delivery over HTTP. A turn still starting is not counted delivered by the gate,
 * a refused one is offered again by its next run, and only Relay's recorded mark
 * stops the gate from asking.
 */
import { spawn } from 'node:child_process';
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { createCollabDelivery, holderKey, parseDeliveryRequest } from '../src/collab-delivery.js';
import { fencedInternalTurn, settleInternalTurn } from '../src/internal-turn-fence.js';

const GATE = fileURLToPath(new URL('../../Scripts/collab-inbox-gate.py', import.meta.url));
const PYTHON = process.env['PYTHON'] ?? 'python3';
const cleanups: Array<() => void> = [];
afterEach(() => { for (const clean of cleanups.splice(0)) clean(); });

function gate(args: string[]): Promise<{ code: number | null; stdout: string; stderr: string }> {
  return new Promise((resolve, reject) => {
    const child = spawn(PYTHON, ['-I', '-B', GATE, ...args], { stdio: ['ignore', 'pipe', 'pipe'] });
    let stdout = '', stderr = '';
    child.stdout.on('data', chunk => { stdout += chunk; });
    child.stderr.on('data', chunk => { stderr += chunk; });
    child.on('error', reject);
    child.on('close', code => resolve({ code, stdout: stdout.trim(), stderr }));
  });
}

describe('collab inbox gate against Relay collaboration delivery', () => {
  it('re-asks a turn still starting, re-offers it once refused, and stops asking only once Relay recorded it', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'collab-gate-relay-'));
    cleanups.push(() => rmSync(dir, { recursive: true, force: true }));
    const key = holderKey('team', 'hestia', 'native-1', 'ownermac');
    const inbox = {
      schema: 'harness.collaboration_inbox/v1', status: 'read_only', actor: 'hestia', coverage: 'complete',
      holder_scope: { namespace: 'team', surface: 'ownermac' }, source: 'journal', unavailable_items: [],
      pull_requests: [], held: [],
      items: [{ work_item_id: 'wi_20261024_001', contract_id: 'op_m', kind: 'request', status: 'pending',
        offered_by: 'pulse', offered_at: '2026-11-28T00:00:00+00:00', main_only: true,
        target: { work_item_id: 'wi_20261024_002', holder: 'recipient_here', holder_key: key } }],
    };
    const harness = join(dir, 'harness-native');
    writeFileSync(harness, `#!/bin/sh\ncat ${JSON.stringify(join(dir, 'inbox.json'))}\n`);
    chmodSync(harness, 0o755);
    writeFileSync(join(dir, 'inbox.json'), JSON.stringify(inbox));

    // The channel hands each turn over; the runtime settles it later, where the turn starts.
    const turns: Array<{ ref: string; sent: (ok: boolean) => void }> = [];
    const deliverInternalTurn = vi.fn((_p: string, _pr: string, _ids: string[], _n?: unknown, ref?: string) =>
      new Promise<boolean>(sent => { turns.push({ ref: ref!, sent }); }));
    const delivery = createCollabDelivery({
      sessions: () => ({ 'u1:hestia': { sessionId: 'native-1' } }),
      live: () => undefined, principalFor: () => 'hestia',
      channelFor: () => ({ deliverInternalTurn }), log: () => {},
    });
    const answers: string[] = [];
    const server: Server = createServer((req, res) => {
      let body = '';
      req.on('data', chunk => { body += chunk; });
      req.on('end', () => {
        void delivery.deliver(parseDeliveryRequest(JSON.parse(body))).then(status => {
          answers.push(status);
          res.writeHead(200, { 'content-type': 'application/json' }).end(JSON.stringify({ ok: true, status }));
        });
      });
    });
    await new Promise<void>(done => server.listen(0, '127.0.0.1', done));
    cleanups.push(() => { delivery.stop(); server.close(); });
    const url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/internal/collab-deliver`;
    const state = join(dir, 'state.json');
    const run = () => gate(['check', '--actor', 'hestia', '--state', state, '--harness', harness, '--relay-url', url]);
    const delivered = () => (JSON.parse(readFileSync(state, 'utf8')) as { delivered: Record<string, unknown> }).delivered;

    // The conversation is still resuming: taken, not recorded by either side.
    expect((await run()).stdout).toBe('COLLAB_INBOX_SKIP');
    // Asked again while it is still starting: the same answer, no second turn, still owed.
    await run();
    expect(answers).toEqual(['accepted', 'accepted']);
    expect(deliverInternalTurn).toHaveBeenCalledTimes(1);
    expect(delivered()).toEqual({});
    // The channel refuses the slow start (its native session changed): the next run offers it again.
    turns[0]!.sent(false);
    await new Promise(done => setImmediate(done));
    await run();
    expect(answers.at(-1)).toBe('accepted');
    expect(deliverInternalTurn).toHaveBeenCalledTimes(2);
    expect(delivered()).toEqual({});
    // It starts there: Relay records it, and from then on the gate stops asking.
    settleInternalTurn(fencedInternalTurn({ type: 'human' }, [], turns[1]!.ref), 'consumed');
    turns[1]!.sent(true);
    await run();
    expect(answers.at(-1)).toBe('duplicate');
    expect(Object.keys(delivered())).toEqual(['op_m']);
    await run();
    expect(answers).toHaveLength(4);
    expect(deliverInternalTurn).toHaveBeenCalledTimes(2);
  }, 30_000);
});
