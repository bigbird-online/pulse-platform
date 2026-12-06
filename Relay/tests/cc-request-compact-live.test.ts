/**
 * Acceptance against the real Claude Code, off by default: it spends a few model
 * turns on the account CC is logged in to. Run it explicitly, from a shell where
 * `claude -p` is logged in:
 *
 *   RELAY_LIVE_CC_COMPACT=1 npx vitest run tests/cc-request-compact-live.test.ts
 *
 * Optional: CLAUDE_BIN (default `claude`), RELAY_LIVE_CC_MODEL (default `haiku`).
 * It checks the stream shapes cc-compact.ts relies on, with the real ComputeCost
 * server in its `--request-compact` form: the tool's name, the main thread's
 * call and result without `parent_tool_use_id`, a subagent's call with it, the
 * top-level `session_id`, and that a one-line `/compact` yields `compact_boundary`.
 */
import { describe, expect, it } from 'vitest';
import { spawn } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { CC_COMPACT_TOOL, CC_SESSION_WI_SERVER, resolveCcSessionWiMcp } from '../src/cc-session-wi-mcp.js';
import { compactRequestState, observeCompactRequest, takeCompactRequest } from '../src/cc-compact.js';
import type { StreamJsonMessage } from '../src/types.js';
import { canonicalPython } from './helpers/canonical-python.js';

const LIVE = process.env['RELAY_LIVE_CC_COMPACT'] === '1';
type Block = { type?: string; id?: string; name?: string; input?: { note?: unknown }; tool_use_id?: string; is_error?: boolean };
const blocks = (record: StreamJsonMessage): Block[] => {
  const content = (record.message as { content?: unknown } | undefined)?.content;
  return Array.isArray(content) ? content as Block[] : [];
};

function runCc(cwd: string, mcpConfig: string, turns: string[]): Promise<StreamJsonMessage[]> {
  const args = ['-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose',
    '--model', process.env['RELAY_LIVE_CC_MODEL'] || 'haiku', '--dangerously-skip-permissions',
    '--strict-mcp-config', '--mcp-config', mcpConfig, '--max-turns', '20'];
  return new Promise((done, fail) => {
    const child = spawn(process.env['CLAUDE_BIN'] || 'claude', args, { cwd, stdio: ['pipe', 'pipe', 'inherit'] });
    let out = '';
    child.stdout.on('data', chunk => { out += String(chunk); });
    child.on('error', fail);
    child.on('exit', () => done(out.split('\n').filter(Boolean).map(raw => JSON.parse(raw) as StreamJsonMessage)));
    for (const content of turns) child.stdin.write(JSON.stringify({ type: 'user', message: { role: 'user', content } }) + '\n');
    child.stdin.end();
  });
}

describe.skipIf(!LIVE)('request_compact against the real CC print mode', () => {
  it('the real stream carries the shapes request_compact recognition relies on', async () => {
    const mcp = resolveCcSessionWiMcp({ python: canonicalPython, pythonPath: resolve('../ComputeCost') });
    expect(mcp?.compactServer).toBeDefined();
    const cwd = mkdtempSync(join(tmpdir(), 'relay-live-compact-'));
    try {
      const records = await runCc(cwd, JSON.stringify({ mcpServers: { [CC_SESSION_WI_SERVER]: mcp!.compactServer } }), [
        `Do exactly two things, then reply OK. (1) Call the tool ${CC_COMPACT_TOOL} yourself with note "main". `
          + `(2) Launch one general-purpose subagent with the Agent tool whose only job is to call ${CC_COMPACT_TOOL} `
          + 'with note "sub" and report back.',
        '/compact 摘要里保留英文词 ALPHAWORD',
      ]);
      const init = records.find(r => r.type === 'system' && r.subtype === 'init') as StreamJsonMessage & { tools?: string[] };
      expect(init?.tools).toContain(CC_COMPACT_TOOL);
      const session = init.session_id;
      const calls = records.filter(r => r.type === 'assistant').flatMap(r => blocks(r)
        .filter(b => b.type === 'tool_use' && b.name === CC_COMPACT_TOOL).map(b => ({ record: r, block: b })));
      const main = calls.find(c => c.block.input?.note === 'main');
      const sub = calls.find(c => c.block.input?.note === 'sub');
      expect(main?.record.session_id).toBe(session);
      expect(main?.record.parent_tool_use_id ?? null).toBeNull();
      expect(typeof sub?.record.parent_tool_use_id).toBe('string');
      const mainResult = records.find(r => r.type === 'user'
        && blocks(r).some(b => b.type === 'tool_result' && b.tool_use_id === main?.block.id));
      expect(mainResult?.parent_tool_use_id ?? null).toBeNull();
      // The recognition itself, over the first turn's records.
      const firstResult = records.findIndex(r => r.type === 'result');
      const state = compactRequestState();
      for (const record of records.slice(0, firstResult)) observeCompactRequest(state, record);
      expect(takeCompactRequest(state, records[firstResult])).toEqual({ note: 'main', sessionId: session });
      // The one-line /compact of the second turn compacts.
      expect(records.slice(firstResult).some(r => r.type === 'system' && r.subtype === 'compact_boundary')).toBe(true);
    } finally {
      rmSync(cwd, { recursive: true, force: true });
    }
  }, 300_000);
});
