import { describe, expect, it } from 'vitest';
import {
  compactRequestState, compactTurn, compactTurnBoundaries, isCompactTurn, observeCompactRequest, takeCompactRequest,
} from '../src/cc-compact.js';
import { CC_COMPACT_TOOL, CC_SESSION_WI_TOOL } from '../src/cc-session-wi-mcp.js';
import { internalTurnRefused } from '../src/internal-turn-fence.js';
import type { StreamJsonMessage } from '../src/types.js';

const SESSION = '5f4add7e-4eff-4878-9c67-5c09e94f17f2';
// Shapes as Relay already reads them: a main-thread record has no parent_tool_use_id (pool.ts
// observeContextAttempt); tool_use and tool_result blocks as work-process-events.ts reads them.
const call = (id: string, input: unknown, extra: Record<string, unknown> = {}, name = CC_COMPACT_TOOL): StreamJsonMessage => ({
  type: 'assistant', session_id: SESSION, ...extra,
  message: { content: [{ type: 'tool_use', id, name, input }] } });
const answer = (id: string, extra: Record<string, unknown> = {}, block: Record<string, unknown> = {}): StreamJsonMessage => ({
  type: 'user', session_id: SESSION, ...extra,
  message: { role: 'user', content: [{ type: 'tool_result', tool_use_id: id, content: [{ type: 'text', text: '已受理' }], ...block }] } });
const success: StreamJsonMessage = { type: 'result', subtype: 'success', is_error: false, session_id: SESSION };

function run(...records: StreamJsonMessage[]) {
  const state = compactRequestState();
  for (const record of records.slice(0, -1)) observeCompactRequest(state, record);
  return takeCompactRequest(state, records.at(-1)!);
}

describe('request_compact recognition', () => {
  it('confirms a main-thread call once its own result comes back without error', () => {
    expect(run(call('toolu_1', { note: '保留 PR 号' }), answer('toolu_1'), success))
      .toEqual({ note: '保留 PR 号', sessionId: SESSION });
    expect(run(call('toolu_1', {}), answer('toolu_1'), success)).toEqual({ note: '', sessionId: SESSION });
  });

  it('another tool returning the same acknowledgement text is not a request', () => {
    expect(run(call('toolu_1', { wi: 'none' }, {}, CC_SESSION_WI_TOOL), answer('toolu_1'), success)).toBeUndefined();
    expect(run(answer('toolu_x'), success)).toBeUndefined();
  });

  it('a subagent call is not a request, nor its result', () => {
    expect(run(call('toolu_1', { note: 'x' }, { parent_tool_use_id: 'toolu_agent' }),
      answer('toolu_1', { parent_tool_use_id: 'toolu_agent' }), success)).toBeUndefined();
    expect(run(call('toolu_1', { note: 'x' }), answer('toolu_1', { parent_tool_use_id: 'toolu_agent' }), success)).toBeUndefined();
  });

  it('a result for another id, an error result or no result at all is not a request', () => {
    expect(run(call('toolu_1', { note: 'x' }), answer('toolu_2'), success)).toBeUndefined();
    expect(run(call('toolu_1', { note: 'x' }), answer('toolu_1', {}, { is_error: true }), success)).toBeUndefined();
    expect(run(call('toolu_1', { note: 'x' }), success)).toBeUndefined();
  });

  it('the same tool name without the server prefix is not a request', () => {
    expect(run(call('toolu_1', { note: 'x' }, {}, 'request_compact'), answer('toolu_1'), success)).toBeUndefined();
    expect(run(call('toolu_1', { note: 'x' }, {}, 'mcp__other__request_compact'), answer('toolu_1'), success)).toBeUndefined();
  });

  it('a note that is not one line of at most 2000 characters is not a request', () => {
    for (const note of ['a\nb', 'a\u2028b', 'x'.repeat(2001), 3]) {
      expect(run(call('toolu_1', { note }), answer('toolu_1'), success)).toBeUndefined();
    }
  });

  it('counts the note in code points: 2000 characters outside the BMP are one line, 2001 are too long', () => {
    expect(run(call('toolu_1', { note: '\u{1F600}'.repeat(2000) }), answer('toolu_1'), success))
      .toEqual({ note: '\u{1F600}'.repeat(2000), sessionId: SESSION });
    expect(run(call('toolu_1', { note: '\u{1F600}'.repeat(2001) }), answer('toolu_1'), success)).toBeUndefined();
  });

  it('a compaction after the request drops it', () => {
    expect(run(call('toolu_1', { note: 'x' }), answer('toolu_1'), { type: 'system', subtype: 'compact_boundary' }, success))
      .toBeUndefined();
  });

  it('a turn that fails or is salvaged honours nothing', () => {
    for (const end of [{ type: 'result', subtype: 'error_during_execution', is_error: true },
      { type: 'result', subtype: 'success', is_error: true }, { type: 'result', subtype: 'success' },
      { type: 'result', subtype: 'success', is_error: false, salvaged: true }] as StreamJsonMessage[]) {
      expect(run(call('toolu_1', { note: 'x' }), answer('toolu_1'), end)).toBeUndefined();
    }
  });

  it('two requests in one turn: the later confirmed one counts', () => {
    expect(run(call('toolu_1', { note: 'first' }), answer('toolu_1'), call('toolu_2', { note: 'second' }), answer('toolu_2'),
      success)).toEqual({ note: 'second', sessionId: SESSION });
    expect(run(call('toolu_1', { note: 'first' }), answer('toolu_1'), call('toolu_2', { note: 'second' }),
      answer('toolu_2', {}, { is_error: true }), success)).toEqual({ note: 'first', sessionId: SESSION });
  });

  it('the result takes the request: the next result finds none', () => {
    const state = compactRequestState();
    observeCompactRequest(state, call('toolu_1', { note: 'x' }));
    observeCompactRequest(state, answer('toolu_1'));
    expect(takeCompactRequest(state, success)).toBeDefined();
    expect(takeCompactRequest(state, success)).toBeUndefined();
  });
});

describe('the compact turn', () => {
  it('is /compact and the note, fenced to the session and the process', () => {
    const turn = compactTurn({ note: '保留 PR 号', sessionId: SESSION, instance: 'proc-1', boundaries: 2 });
    expect(turn.content).toBe('/compact 保留 PR 号');
    expect(turn.delivery_visibility).toBe('control');
    expect(isCompactTurn(turn)).toBe(true);
    expect(compactTurnBoundaries(turn)).toBe(2);
    expect(internalTurnRefused(turn, { sessionId: SESSION, instance: 'proc-1' })).toBe(false);
    expect(internalTurnRefused(turn, { sessionId: SESSION, instance: 'proc-2' })).toBe(true);
    expect(internalTurnRefused(turn, { sessionId: SESSION })).toBe(true);
    expect(internalTurnRefused(turn, { sessionId: 'other', instance: 'proc-1' })).toBe(true);
  });

  it('an empty note is /compact alone', () => {
    expect(compactTurn({ note: '', sessionId: SESSION, instance: 'p', boundaries: 0 }).content).toBe('/compact');
  });

  it('keeps its fences through the JSON of a persisted queue record', () => {
    const turn = JSON.parse(JSON.stringify(compactTurn({ note: 'x', sessionId: SESSION, instance: 'proc-1', boundaries: 0 })));
    expect(isCompactTurn(turn)).toBe(true);
    expect(internalTurnRefused(turn, { sessionId: SESSION, instance: 'proc-9' })).toBe(true);
  });

  it('a human message reading /compact is not the compact turn', () => {
    expect(isCompactTurn({ type: 'human', content: '/compact x' })).toBe(false);
  });
});
